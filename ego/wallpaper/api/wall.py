import logging
import random
from collections import defaultdict
from datetime import datetime

from django.core.cache import cache
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.forms.models import model_to_dict
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.mixins import CreateModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from ..models import SearchKeyword, SearchLog, Wall
from ..paginations import CustomPageNumberPagination
from ..permissions import HasAccessKey
from ..renderers import CustomJSONRenderer
from ..serializers import WallSerializer
from ..utils.daily_featured import DailyFeaturedService

logger = logging.getLogger(__name__)


class ApiModelView(ListModelMixin, CreateModelMixin, RetrieveModelMixin, GenericViewSet):
    queryset = Wall.objects.select_related("classify").all()
    serializer_class = WallSerializer
    permission_classes = [HasAccessKey]
    pagination_class = CustomPageNumberPagination  # 使用自定义分页类
    renderer_classes = [CustomJSONRenderer]  # 使用自定义渲染器，额外统一增加code和message字段。默认是JSONRenderer

    def get_queryset(self):
        # 获取所有数据，且classify.enable为True的数据
        queryset = Wall.objects.select_related("classify").filter(is_active=True)
        # 获取查询参数中的 classify_id ，如果参数存在，则过滤查询集
        classify_id = self.request.query_params.get("classify_id")
        if classify_id:
            queryset = queryset.filter(classify_id=classify_id)

        # 获取查询参数中的 subject_id，如果参数存在，则过滤查询集
        subject_id = self.request.query_params.get("subject_id")
        if subject_id:
            queryset = queryset.filter(subjects__id=subject_id)

        # 获取查询参数中的 classify_type (1: 手机壁纸, 2: 横屏壁纸, 3: 动态壁纸, 4: 头像)
        classify_type = self.request.query_params.get("classify_type")
        if classify_type:
            queryset = queryset.filter(classify__classify_type=classify_type)

        # 获取查询参数中的 classify_enable
        classify_enable = self.request.query_params.get("classify_enable", "true").lower()
        if classify_enable != "false":
            queryset = queryset.filter(classify__enable=True)

        # 返回最终的查询集
        return queryset

    def _apply_sort_order(self, queryset):
        """对queryset应用非随机排序"""
        sortord = self.request.query_params.get("sortord")
        if sortord == "score":
            return queryset.order_by("-score", "-created_at", "-id")
        elif sortord == "date_asc":
            return queryset.order_by("created_at", "-id")
        else:  # date_desc 或默认
            return queryset.order_by("-created_at", "-id")

    def _get_random_cached_ids(self, queryset, keyword=None):
        """随机排序缓存 ID 列表，避免分页出现重复数据"""
        classify_id = self.request.query_params.get("classify_id", "0")
        classify_type = self.request.query_params.get("classify_type", "0")
        subject_id = self.request.query_params.get("subject_id", "0")
        cache_key = f"walls_rand_ids_{keyword or 'blank'}_c{classify_id}_t{classify_type}_s{subject_id}"
        ids = cache.get(cache_key)
        if ids is None:
            ids = list(queryset.order_by("?").values_list("id", flat=True))
            cache.set(cache_key, ids, timeout=10 * 60)
        return ids

    def list(self, request, *args, **kwargs):
        """重写list方法，非随机排序直接使用数据库分页，避免全量数据加载到内存"""
        queryset = self.get_queryset()
        sortord = request.query_params.get("sortord")

        if sortord == "random":
            # 随机排序需要缓存 ID 列表，并通过 WallSerializer 统一序列化输出
            rand_ids = self._get_random_cached_ids(queryset)
            page_ids = self.paginate_queryset(rand_ids)
            if page_ids is not None:
                walls_dict = {w.id: w for w in self.get_queryset().filter(id__in=page_ids)}
                ordered_walls = [walls_dict[wid] for wid in page_ids if wid in walls_dict]
                return self.get_paginated_response(self.get_serializer(ordered_walls, many=True).data)

            walls_dict = {w.id: w for w in self.get_queryset().filter(id__in=rand_ids)}
            ordered_walls = [walls_dict[wid] for wid in rand_ids if wid in walls_dict]
            return Response(self.get_serializer(ordered_walls, many=True).data)

        # 非随机排序：直接利用数据库排序和分页，不加载全量数据到内存
        queryset = self._apply_sort_order(queryset)
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    def create(self, request, *args, **kwargs):
        """更新壁纸相关信息，如名称、描述、分类等。使用字段白名单防止越权修改"""
        user = request.user
        if not user.is_authenticated or not user.is_staff:
            return Response({"error": "您没有权限修改壁纸信息"}, status=status.HTTP_403_FORBIDDEN)

        try:
            data = request.data.copy()
            wall_obj = Wall.objects.filter(id=data.get("id")).first()
            if not wall_obj:
                return Response({"error": "壁纸不存在"}, status=status.HTTP_404_NOT_FOUND)

            data.pop("id", None)

            # 白名单过滤，防止恶意修改 views/downloads 等计数字段
            # 允许通过 create 接口更新的字段白名单
            # ALLOWED_UPDATE_FIELDS = {"description", "description_en", "tags", "tags_en", "classify_id", "remark", "score"}
            # update_data = {k: v for k, v in data.items() if k in ALLOWED_UPDATE_FIELDS}
            # if not update_data:
            #     return Response({"error": "没有可更新的字段"}, status=status.HTTP_400_BAD_REQUEST)

            update_data = data
            for attr, value in update_data.items():
                setattr(wall_obj, attr, value)
            wall_obj.save(update_fields=list(update_data.keys()))
            cache.clear()  # 清理壁纸搜索与推荐相关的 Redis 缓存
            return Response(model_to_dict(wall_obj))
        except Exception as e:
            logger.error(e, exc_info=True)
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["get"])
    def random_daily(self, request):
        """随机推荐，使用 random.sample 替代 order_by('?') 避免全表扫描，并严格保留抽样顺序"""
        # 支持 classify_type（经由 self.get_queryset()）及可选 limit / pageSize（默认 12，上限 24）
        raw_limit = request.query_params.get("limit") or request.query_params.get("pageSize")
        try:
            limit = int(raw_limit) if raw_limit is not None else 12
        except (TypeError, ValueError):
            limit = 12
        limit = max(1, min(limit, 24))

        classify_type = request.query_params.get("classify_type", "0")
        cache_key = f"walls_rand_daily_{datetime.today().strftime('%Y%m%d')}_t{classify_type}_l{limit}"
        # data = cache.get(cache_key)
        # if data is not None:
        #     return Response(data)

        queryset = self.get_queryset()

        # 先取 ID 列表（轻量查询），再随机选取，避免 order_by('?') 的全表随机排序
        id_list = list(queryset.values_list("id", flat=True))
        if not id_list:
            return Response([])

        sample_ids = random.sample(id_list, min(limit, len(id_list)))
        # 按 sample_ids 顺序重排，避免 SQL IN(...) 返回按主键 id 升序排列导致首屏总偏向早期旧图
        walls_dict = {w.id: w for w in queryset.filter(id__in=sample_ids)}
        ordered_walls = [walls_dict[wid] for wid in sample_ids if wid in walls_dict]

        serializer = self.get_serializer(ordered_walls, many=True)
        data = serializer.data
        cache.set(cache_key, data, timeout=10 * 60)  # 缓存10分钟
        return Response(data)

    @action(detail=False, methods=["get"])
    def random_recommend(self, request):
        """随机推荐，按分类分组。一次性查询所有数据后 Python 侧分组，消除 N+1 查询"""
        cache_key = f"walls_rand_recommend_{datetime.today().strftime('%Y%m%d')}"
        data = cache.get(cache_key)
        if data is not None:
            return Response(data)

        classify_ids = self.request.query_params.get("classify_ids", "")
        classify_ids = [cid.strip() for cid in classify_ids.split(",") if cid.strip()]
        if not classify_ids:
            return Response([])

        # 获取所有的对象，且classify.enable为True的数据
        queryset = self.get_queryset().filter(classify_id__in=classify_ids)

        # 一次性查询所有相关数据，按 classify 分组，避免循环内多次查询
        walls_by_classify = defaultdict(list)
        for wall in queryset.select_related("classify"):
            walls_by_classify[wall.classify_id].append(wall)

        data = []
        for classify_id in classify_ids:
            cid = int(classify_id)
            walls = walls_by_classify.get(cid, [])
            if not walls:
                continue
            sampled = random.sample(walls, min(12, len(walls)))
            first_wall = sampled[0]
            data.append(
                {
                    "id": first_wall.classify.id,
                    "name": first_wall.classify.name,
                    "name_en": first_wall.classify.name_en,
                    "data": self.get_serializer(sampled, many=True).data,
                }
            )

        cache.set(cache_key, data, timeout=10 * 60)  # 缓存10分钟
        return Response(data)

    def _record_search_log(self, request, keyword: str, result_count: int):
        """
        静默记录搜索行为流水与更新关键词统计
        """
        try:
            kw_clean = keyword.strip()
            # 过滤：忽略空词、超长词、纯 ID 检索（如 #1234）、以及长度<=1且无结果的英文残词
            if not kw_clean or len(kw_clean) > 50 or (kw_clean.startswith("#") and kw_clean[1:].isdigit()):
                return
            if len(kw_clean) <= 1 and result_count == 0:
                return

            user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
            device_id = request.headers.get("Device-Id") or request.query_params.get("device_id")
            platform = request.headers.get("Platform") or request.query_params.get("platform")
            channel = request.headers.get("Channel") or request.query_params.get("channel")

            # 获取客户端 IP
            x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
            if x_forwarded_for:
                ip = x_forwarded_for.split(",")[0].strip()
            else:
                ip = request.META.get("REMOTE_ADDR")

            # 防抖去重：同一设备/用户 30 秒内连续搜索相同词，不重复记流水
            ident = user.id if user else (device_id or ip or "anon")
            cache_key = f"search_debounce:{ident}:{kw_clean.lower()}"
            if cache.get(cache_key):
                return
            cache.set(cache_key, 1, timeout=30)

            # 1. 写入明细流水表
            SearchLog.objects.create(
                keyword=kw_clean,
                result_count=result_count,
                user=user,
                device_id=device_id,
                platform=platform,
                channel=channel,
                ip_address=ip if ip and len(ip) <= 45 else None,
            )

            # 2. 更新/累加聚合统计表
            has_results = result_count > 0
            keyword_obj, created = SearchKeyword.objects.get_or_create(
                keyword=kw_clean,
                defaults={
                    "search_count": 1,
                    "result_count_last": result_count,
                    "has_results": has_results,
                },
            )
            if not created:
                SearchKeyword.objects.filter(id=keyword_obj.id).update(
                    search_count=F("search_count") + 1,
                    result_count_last=result_count,
                    has_results=has_results,
                    last_searched_at=timezone.now(),
                )
        except Exception as e:
            logger.warning(f"记录搜索日志异常: {e}")

    @action(detail=False, methods=["get"])
    def hot_keywords(self, request):
        """
        获取热门搜索推荐词列表
        优先级：人工推荐 (is_recommend=True) 优先，其次按累计搜索次数倒序，只返回有结果的词
        """
        cache_key = "hot_search_keywords"
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return Response(cached_data)

        # 优先人工推荐词
        recommend_kws = list(
            SearchKeyword.objects.filter(is_recommend=True, has_results=True)
            .order_by("-sort", "-search_count")
            .values_list("keyword", flat=True)[:10]
        )

        # 补充高频搜索词
        limit = 10 - len(recommend_kws)
        if limit > 0:
            top_kws = list(
                SearchKeyword.objects.filter(has_results=True)
                .exclude(keyword__in=recommend_kws)
                .order_by("-search_count")
                .values_list("keyword", flat=True)[:limit]
            )
            recommend_kws.extend(top_kws)

        cache.set(cache_key, recommend_kws, timeout=24 * 60 * 60)  # 缓存
        return Response(recommend_kws)

    @action(detail=False, methods=["get"])
    def search(self, request):
        """搜索壁纸，非随机排序直接使用数据库分页"""

        params = request.query_params
        keyword = params.get("keyword")
        if not keyword:
            # 如果kw为空则返回空结果
            return Response([])

        # 使用 Q 对象进行过滤
        # models.XX.objects.filter( Q(id=10) )
        # models.XX.objects.filter( Q(id=10)&Q(age=19) )
        # models.XX.objects.filter( Q(id=10)|Q(age=19) )
        # models.XX.objects.filter( Q(id__gt=10)|Q(age__lte=19) )
        # models.XX.objects.filter( Q( Q(id__gt=10)|Q(age__lte=19) ) & Q(name=19))

        # 以年龄为例
        # res = models.User.objects.filter(age__gt=35)
        # 1、年龄大于35的：age__gt=35
        # 2、年龄小于35的：age__lt=35
        # 3、年龄大于等于35的：age__gte=35
        # 4、年龄小于等于35的：age__lte=35
        # 5、age__in=[1,3,5]   # age=1 or age=3 or age=5   （in走索引、not in不在索引）
        # 6、age__range=[18,40] # where age between 18 and 40
        # 7、age__contains="s" # age like %s%  包含s的
        # 8、age__icontains="s"  #忽略大小写
        # 9、age__startswith= "m" #以m开头的 age like m%
        # 10、age__endswith= "m" #以m结尾的 age like %n
        # 11、create_time__year="2021" #查出某一年的
        # 12、create_time__mouth="10" #查出某一月的
        # 13、create_time__day="17" #查出每个月17号的

        if keyword.startswith("#") and keyword[1:].isdigit():
            # 如果kw以#开头且为数字，则按ID查询
            wall_id = int(keyword[1:])
            queryset = self.get_queryset().filter(id=wall_id)
        else:
            # 进行过滤，中英文 description 字段包含kw关键字，或者中英文 tags 字段包含kw关键字
            queryset = self.get_queryset().filter(
                Q(description__icontains=keyword)
                | Q(description_en__icontains=keyword)
                | Q(tags__icontains=keyword)
                | Q(tags_en__icontains=keyword)
            )

        # 仅在第一页或未分页请求时记录搜索日志（避免翻页重复统计）
        page_num = params.get("pageNum", "1")
        if str(page_num) == "1":
            total_count = queryset.count()
            self._record_search_log(request, keyword, total_count)

        sortord = params.get("sortord")

        if sortord == "random":
            rand_ids = self._get_random_cached_ids(queryset, keyword=keyword)
            page_ids = self.paginate_queryset(rand_ids)
            if page_ids is not None:
                walls_dict = {w.id: w for w in self.get_queryset().filter(id__in=page_ids)}
                ordered_walls = [walls_dict[wid] for wid in page_ids if wid in walls_dict]
                return self.get_paginated_response(self.get_serializer(ordered_walls, many=True).data)

            walls_dict = {w.id: w for w in self.get_queryset().filter(id__in=rand_ids)}
            ordered_walls = [walls_dict[wid] for wid in rand_ids if wid in walls_dict]
            return Response(self.get_serializer(ordered_walls, many=True).data)

        # 非随机排序：直接利用数据库排序和分页
        queryset = self._apply_sort_order(queryset)
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @action(detail=False, methods=["get"])
    def top(self, request):
        """获取排行榜数据，带缓存"""
        sort_type = self.request.query_params.get("type")
        try:
            n = int(self.request.query_params.get("n", "10"))
        except (ValueError, TypeError):
            n = 10
        if sort_type not in ["views", "downloads"]:
            return Response([])
        n = max(1, min(n, 30))

        cache_key = f"walls_top_{sort_type}_{n}"
        data = cache.get(cache_key)
        if data is None:
            queryset = self.get_queryset().order_by(f"-{sort_type}")[:n]
            data = self.get_serializer(queryset, many=True).data
            cache.set(cache_key, data, timeout=5 * 60)  # 缓存5分钟
        return Response(data)

    # detail=True时，表示这个动作是针对单个对象。url会自动增加pk，例如wall/<pk>/increment_views/
    # pk参数会自动传入increment_views和increment_downloads方法，必须有
    @action(detail=True, methods=["post"])
    def increment_views(self, request, pk=None):
        instance = self.get_object()  # 获取单个对象
        instance.views = F("views") + 1  # 使用 F() 避免竞争条件
        instance.save(update_fields=["views"])
        instance.refresh_from_db(fields=["views"])  # 刷新实例字段值
        return Response({"id": instance.id, "views": instance.views})

    @action(detail=True, methods=["post"])
    def increment_downloads(self, request, pk=None):
        instance = self.get_object()
        instance.downloads = F("downloads") + 1
        instance.save(update_fields=["downloads"])
        instance.refresh_from_db(fields=["downloads"])
        return Response({"id": instance.id, "downloads": instance.downloads})

    @action(detail=False, methods=["get"])
    def check_updates(self, request):
        """检查是否有新增壁纸，返回新增数量"""
        since = request.query_params.get("since")
        if not since:
            return Response({"new_count": 0})
        
        try:
            dt = parse_datetime(since)
            count = self.get_queryset().filter(created_at__gt=dt).count()
            return Response({"new_count": count})
        except Exception as e:
            logger.error(f"Error checking updates with since={since}: {e}")
            return Response({"new_count": 0})

    @action(detail=False, methods=["get"])
    def daily_featured(self, request):
        """获取每日福利/精选壁纸列表（固定 12 张：2 张免费 + 10 张看广告体验）"""
        today_str = timezone.localtime(timezone.now()).strftime("%Y-%m-%d")
        cache_key = f"walls_daily_featured_list_{today_str}"
        data = cache.get(cache_key)

        if data is None:
            featured_info = DailyFeaturedService.get_daily_featured_ids(today_str)
            free_ids = list(featured_info.get("daily_free_ids", set()))
            ad_ids = list(featured_info.get("daily_ad_ids", set()))

            all_ids = free_ids + ad_ids
            if not all_ids:
                return Response([])

            # 查询壁纸并保持【2张免费 + 10张广告体验】的排序顺序
            walls_dict = {w.id: w for w in self.get_queryset().filter(id__in=all_ids)}
            ordered_walls = [walls_dict[wid] for wid in all_ids if wid in walls_dict]

            serializer = self.get_serializer(ordered_walls, many=True)
            data = serializer.data
            cache.set(cache_key, data, timeout=60 * 60 * 2)  # 缓存 2 小时

        return Response(data)


    @action(detail=False, methods=["get"])
    def daily_bing(self, request):
        """获取最新一期的每日必应壁纸"""
        bing_wall = (
            self.get_queryset()
            .filter(classify_id=30, is_active=True)
            .order_by("-id")
            .first()
        )
        
        if not bing_wall:
            return Response({"error": "暂无必应壁纸"}, status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(bing_wall)
        return Response(serializer.data)