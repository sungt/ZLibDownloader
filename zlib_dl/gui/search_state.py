"""搜索条件快照：预设、摘要和异步请求共用同一份明确状态。"""
from .. import config
from .widgets import YEAR_FILTER_LABELS

AVAILABILITY_LABELS = {'records': '隐藏下载记录', 'available': '隐藏本地可用'}


def snapshot(host):
    return {
        'schema_version': 2,
        'query': host.search_var.get(),
        'language': host.search_language_var.get(),
        'advanced': {key: var.get() for key, var in host._search_advanced.items()},
        'year_filter': host.search_year_filter.get(),
        'server_order': host.search_server_order_var.get(),
        'sort': host.search_sort_var.get(),
        'descending': bool(host._search_sort_descending),
        'secondary': host.search_secondary_var.get(),
        'rating': host.search_rating_var.get() if hasattr(host, 'search_rating_var') else '',
        'group_versions': bool(host.search_group_var.get()),
        'only_undownloaded': bool(host.search_only_undownloaded.get()),
        'availability': host.search_availability_var.get(),
        'download_mode': host.search_download_mode_var.get(),
        'page_size': host.page_size('search'),
    }


def restore(host, state):
    """旧预设缺少的条件回到确定的默认值，不继承当前表单中的残留条件。"""
    host.search_var.set(str(state.get('query') or ''))
    language = state.get('language', '全部')
    host.search_language_var.set(language if language in config.LANGUAGE_LABELS.values() else '全部')
    advanced = state.get('advanced')
    advanced = advanced if isinstance(advanced, dict) else {}
    for key, var in host._search_advanced.items():
        var.set(str(advanced.get(key) or ''))
    year = state.get('year_filter', '全部')
    host.search_year_filter.set(year if year in YEAR_FILTER_LABELS else '全部')
    order = state.get('server_order', '相关性')
    host.search_server_order_var.set(order if order in ('相关性', '最新收录') else '相关性')
    sort = state.get('sort', '默认')
    choices = list(host.search_sort_combo.cget('values'))
    host.search_sort_var.set(sort if sort in choices else '默认')
    host._search_sort_descending = bool(state.get('descending', False))
    host.search_secondary_var.set('大小' if state.get('secondary') == '大小' else '书名')
    if hasattr(host, 'search_rating_var'):
        from ..rating_filter import ANY_LABEL, RATING_CHOICES
        host.search_rating_var.set(state.get('rating') if state.get('rating') in RATING_CHOICES else ANY_LABEL)
    host.search_group_var.set(bool(state.get('group_versions', False)))
    host.search_only_undownloaded.set(bool(state.get('only_undownloaded', False)))
    availability = state.get('availability', AVAILABILITY_LABELS['records'])
    host.search_availability_var.set(availability if availability in AVAILABILITY_LABELS.values() else AVAILABILITY_LABELS['records'])
    mode = state.get('download_mode', config.DOWNLOAD_MODES[host.ctx.settings.download_mode])
    host.search_download_mode_var.set(mode if mode in config.DOWNLOAD_MODES.values() else config.DOWNLOAD_MODES['prefer'])
    if state.get('page_size') in config.PAGE_SIZE_CHOICES['search']:
        host.set_page_size('search', state['page_size'])
        host.search_pager.size_var.set(str(state['page_size']))
    host._apply_search_sort()
    host.refresh_search_filter_summary()


def summary(state):
    parts = []
    if state.get('language') not in ('全部', '', None):
        parts.append('语言 ' + str(state['language']))
    names = {'title': '书名', 'author': '作者', 'isbn': 'ISBN', 'extension': '格式',
             'year_from': '出版年起', 'year_to': '出版年止', 'min_size': '本页最小 MiB', 'max_size': '本页最大 MiB'}
    for key, value in state.get('advanced', {}).items():
        if str(value).strip():
            parts.append('%s %s' % (names.get(key, key), str(value).strip()))
    if state.get('year_filter') not in ('全部', '', None):
        parts.append('本页 ' + str(state['year_filter']))
    if state.get('only_undownloaded'):
        parts.append('本页 ' + str(state.get('availability', AVAILABILITY_LABELS['records'])))
    if state.get('group_versions'):
        parts.append('本页合并版本')
    from ..rating_filter import threshold
    if threshold(state.get('rating')):
        parts.append('本页 ' + str(state['rating']))
    return parts
