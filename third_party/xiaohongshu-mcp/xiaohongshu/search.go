package xiaohongshu

import (
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"time"

	"github.com/go-rod/rod"
	"github.com/xpzouying/xiaohongshu-mcp/errors"
)

type SearchResult struct {
	Search struct {
		Feeds FeedsValue `json:"feeds"`
	} `json:"search"`
}

// FilterOption 筛选选项结构体
type FilterOption struct {
	SortBy      string `json:"sort_by,omitempty" jsonschema:"排序依据: 综合|最新|最多点赞|最多评论|最多收藏,默认为'综合'"`
	NoteType    string `json:"note_type,omitempty" jsonschema:"笔记类型: 不限|视频|图文,默认为'不限'"`
	PublishTime string `json:"publish_time,omitempty" jsonschema:"发布时间: 不限|一天内|一周内|半年内,默认为'不限'"`
	SearchScope string `json:"search_scope,omitempty" jsonschema:"搜索范围: 不限|已看过|未看过|已关注,默认为'不限'"`
	Location    string `json:"location,omitempty" jsonschema:"位置距离: 不限|同城|附近,默认为'不限'"`
}

// internalFilterOption 内部使用的筛选选项(基于索引)
type internalFilterOption struct {
	FiltersIndex int    // 筛选组索引
	TagsIndex    int    // 标签索引
	Text         string // 标签文本描述
}

// 预定义的筛选选项映射表（内部使用）
var filterOptionsMap = map[int][]internalFilterOption{
	1: { // 排序依据
		{FiltersIndex: 1, TagsIndex: 1, Text: "综合"},
		{FiltersIndex: 1, TagsIndex: 2, Text: "最新"},
		{FiltersIndex: 1, TagsIndex: 3, Text: "最多点赞"},
		{FiltersIndex: 1, TagsIndex: 4, Text: "最多评论"},
		{FiltersIndex: 1, TagsIndex: 5, Text: "最多收藏"},
	},
	2: { // 笔记类型
		{FiltersIndex: 2, TagsIndex: 1, Text: "不限"},
		{FiltersIndex: 2, TagsIndex: 2, Text: "视频"},
		{FiltersIndex: 2, TagsIndex: 3, Text: "图文"},
	},
	3: { // 发布时间
		{FiltersIndex: 3, TagsIndex: 1, Text: "不限"},
		{FiltersIndex: 3, TagsIndex: 2, Text: "一天内"},
		{FiltersIndex: 3, TagsIndex: 3, Text: "一周内"},
		{FiltersIndex: 3, TagsIndex: 4, Text: "半年内"},
	},
	4: { // 搜索范围
		{FiltersIndex: 4, TagsIndex: 1, Text: "不限"},
		{FiltersIndex: 4, TagsIndex: 2, Text: "已看过"},
		{FiltersIndex: 4, TagsIndex: 3, Text: "未看过"},
		{FiltersIndex: 4, TagsIndex: 4, Text: "已关注"},
	},
	5: { // 位置距离
		{FiltersIndex: 5, TagsIndex: 1, Text: "不限"},
		{FiltersIndex: 5, TagsIndex: 2, Text: "同城"},
		{FiltersIndex: 5, TagsIndex: 3, Text: "附近"},
	},
}

// convertToInternalFilters 将 FilterOption 转换为内部的 internalFilterOption 列表
func convertToInternalFilters(filter FilterOption) ([]internalFilterOption, error) {
	var internalFilters []internalFilterOption

	// 处理排序依据
	if filter.SortBy != "" {
		internal, err := findInternalOption(1, filter.SortBy)
		if err != nil {
			return nil, fmt.Errorf("排序依据错误: %w", err)
		}
		internalFilters = append(internalFilters, internal)
	}

	// 处理笔记类型
	if filter.NoteType != "" {
		internal, err := findInternalOption(2, filter.NoteType)
		if err != nil {
			return nil, fmt.Errorf("笔记类型错误: %w", err)
		}
		internalFilters = append(internalFilters, internal)
	}

	// 处理发布时间
	if filter.PublishTime != "" {
		internal, err := findInternalOption(3, filter.PublishTime)
		if err != nil {
			return nil, fmt.Errorf("发布时间错误: %w", err)
		}
		internalFilters = append(internalFilters, internal)
	}

	// 处理搜索范围
	if filter.SearchScope != "" {
		internal, err := findInternalOption(4, filter.SearchScope)
		if err != nil {
			return nil, fmt.Errorf("搜索范围错误: %w", err)
		}
		internalFilters = append(internalFilters, internal)
	}

	// 处理位置距离
	if filter.Location != "" {
		internal, err := findInternalOption(5, filter.Location)
		if err != nil {
			return nil, fmt.Errorf("位置距离错误: %w", err)
		}
		internalFilters = append(internalFilters, internal)
	}

	return internalFilters, nil
}

// findInternalOption 根据筛选组索引和文本查找内部筛选选项
func findInternalOption(filtersIndex int, text string) (internalFilterOption, error) {
	options, exists := filterOptionsMap[filtersIndex]
	if !exists {
		return internalFilterOption{}, fmt.Errorf("筛选组 %d 不存在", filtersIndex)
	}

	for _, option := range options {
		if option.Text == text {
			return option, nil
		}
	}

	return internalFilterOption{}, fmt.Errorf("在筛选组 %d 中未找到文本 '%s'", filtersIndex, text)
}

// validateInternalFilterOption 验证内部筛选选项是否在有效范围内
func validateInternalFilterOption(filter internalFilterOption) error {
	// 检查筛选组索引是否有效
	if filter.FiltersIndex < 1 || filter.FiltersIndex > 5 {
		return fmt.Errorf("无效的筛选组索引 %d，有效范围为 1-5", filter.FiltersIndex)
	}

	// 检查标签索引是否在对应筛选组的有效范围内
	options, exists := filterOptionsMap[filter.FiltersIndex]
	if !exists {
		return fmt.Errorf("筛选组 %d 不存在", filter.FiltersIndex)
	}

	if filter.TagsIndex < 1 || filter.TagsIndex > len(options) {
		return fmt.Errorf("筛选组 %d 的标签索引 %d 超出范围，有效范围为 1-%d",
			filter.FiltersIndex, filter.TagsIndex, len(options))
	}

	return nil
}

type SearchAction struct {
	page *rod.Page
}

const searchPageStatusScript = `() => {
	const state = window.__INITIAL_STATE__;
	let data = null;
	if (state && state.search && state.search.feeds) {
		const feeds = state.search.feeds;
		data = feeds.value !== undefined ? feeds.value : feeds._value;
	}
	const text = document.body ? document.body.innerText : "";
	return JSON.stringify({
		ready: (Array.isArray(data) && data.length > 0) || /暂无相关|没有找到|未找到相关|搜索无结果/.test(text),
		risk: /Requests too frequent|请求过于频繁|Security Verification|安全验证/.test(document.title + ' ' + text),
		feedCount: Array.isArray(data) ? data.length : null,
		url: location.href,
		title: document.title,
		stateKeys: state ? Object.keys(state) : [],
		searchKeys: state && state.search ? Object.keys(state.search) : [],
		cardCount: document.querySelectorAll('section.note-item, div.note-item, a.cover').length,
		body: text.replace(/\s+/g, ' ').slice(0, 300)
	});
}`

func waitForSearchResults(page *rod.Page) error {
	deadline := time.Now().Add(30 * time.Second)
	detail := "页面诊断尚未就绪"
	for time.Now().Before(deadline) {
		result, err := page.Eval(searchPageStatusScript)
		if err == nil {
			detail = result.Value.Str()
			var status struct {
				Ready bool `json:"ready"`
				Risk  bool `json:"risk"`
			}
			if json.Unmarshal([]byte(detail), &status) == nil {
				if status.Risk {
					return fmt.Errorf("检测到平台安全验证或请求过于频繁，已停止请求；请至少等待 30 分钟后人工重试")
				}
				if status.Ready {
					return nil
				}
			}
		} else {
			detail = "页面诊断读取失败: " + err.Error()
		}
		time.Sleep(500 * time.Millisecond)
	}
	return fmt.Errorf("搜索结果在 30 秒内未加载，请在可见浏览器中检查登录、验证码或风控提示；页面诊断: %s", detail)
}

func NewSearchAction(page *rod.Page) *SearchAction {
	pp := page.Timeout(60 * time.Second)

	return &SearchAction{page: pp}
}

type filterState struct {
	GroupCount   int    `json:"groupCount"`
	Found        bool   `json:"found"`
	ClassName    string `json:"className"`
	AriaSelected string `json:"ariaSelected"`
	Active       bool   `json:"active"`
	Fingerprint  string `json:"fingerprint"`
}

const filterStateScript = `(groupIndex, text, click) => {
	const groups = [...document.querySelectorAll('div.filter-panel div.filters')];
	const group = groups[groupIndex - 1];
	const option = group ? [...group.querySelectorAll('div.tags')].find(node => node.innerText.trim() === text) : null;
	const feeds = window.__INITIAL_STATE__?.search?.feeds;
	const data = feeds?.value ?? feeds?._value ?? null;
	const fingerprint = JSON.stringify(data).slice(0, 2048);
	if (!option) return JSON.stringify({groupCount: groups.length, found: false, fingerprint});
	if (click) {
		option.scrollIntoView({block: 'nearest'});
		option.click();
	}
	const className = option.className || '';
	const ariaSelected = option.getAttribute('aria-selected') || '';
	const active = ariaSelected === 'true' || option.getAttribute('data-selected') === 'true' ||
		/(active|selected|checked)/i.test(className) || !!option.querySelector('.active,.selected,.checked');
	return JSON.stringify({groupCount: groups.length, found: true, className, ariaSelected, active, fingerprint});
}`

func readFilterState(page *rod.Page, filter internalFilterOption, click bool) (filterState, error) {
	result, err := page.Timeout(5*time.Second).Eval(filterStateScript, filter.FiltersIndex, filter.Text, click)
	if err != nil {
		return filterState{}, err
	}
	var state filterState
	if err := json.Unmarshal([]byte(result.Value.Str()), &state); err != nil {
		return filterState{}, fmt.Errorf("筛选诊断返回无效: %w", err)
	}
	return state, nil
}

func applyFilterByText(page *rod.Page, filter internalFilterOption) error {
	before, err := readFilterState(page, filter, true)
	if err != nil {
		return fmt.Errorf("执行「%s」的 DOM 点击失败: %w", filter.Text, err)
	}
	if !before.Found {
		return fmt.Errorf("筛选面板中未找到「%s」（筛选组数: %d）", filter.Text, before.GroupCount)
	}

	last := before
	deadline := time.Now().Add(12 * time.Second)
	for time.Now().Before(deadline) {
		state, stateErr := readFilterState(page, filter, false)
		if stateErr == nil {
			last = state
			if state.Active && state.Fingerprint != before.Fingerprint {
				return nil
			}
		}
		time.Sleep(300 * time.Millisecond)
	}
	return fmt.Errorf("「%s」未经确认生效：筛选组=%d，找到=%t，前类=%q，后类=%q，后 aria-selected=%q，已激活=%t，搜索结果已刷新=%t", filter.Text, last.GroupCount, last.Found, before.ClassName, last.ClassName, last.AriaSelected, last.Active, last.Fingerprint != before.Fingerprint)
}

func (s *SearchAction) Search(ctx context.Context, keyword string, filters ...FilterOption) ([]Feed, error) {
	// 小红书搜索页会持续产生网络请求，MustWaitStable 在可见浏览器模式下可能永不返回。
	// 使用独立硬超时，等待文档加载和初始状态即可继续解析结果。
	searchCtx, cancel := context.WithTimeout(ctx, 105*time.Second)
	defer cancel()
	page := s.page.Context(searchCtx)

	searchURL := makeSearchURL(keyword)
	page.MustNavigate(searchURL)
	page.MustWaitLoad()

	if err := waitForSearchResults(page); err != nil {
		return nil, err
	}

	// 如果有筛选条件，则应用筛选
	if len(filters) > 0 {
		// 将所有 FilterOption 转换为内部筛选选项
		var allInternalFilters []internalFilterOption
		for _, filter := range filters {
			internalFilters, err := convertToInternalFilters(filter)
			if err != nil {
				return nil, fmt.Errorf("筛选选项转换失败: %w", err)
			}
			allInternalFilters = append(allInternalFilters, internalFilters...)
		}

		// 验证所有内部筛选选项
		for _, filter := range allInternalFilters {
			if err := validateInternalFilterOption(filter); err != nil {
				return nil, fmt.Errorf("筛选选项验证失败: %w", err)
			}
		}

		// 小红书筛选面板会随页面版本调整。不要让 MustHover 的 panic 使整次采集
		// 卡死；短时找不到筛选控件时保留默认搜索结果并继续返回。
		filterButton, err := page.Timeout(8 * time.Second).Element(`div.filter`)
		if err == nil {
			err = filterButton.Hover()
		}
		if err != nil {
			return nil, fmt.Errorf("筛选控件不可用: %w", err)
		}

		// 等待筛选面板出现（最多 8 秒）
		if _, err := page.Timeout(8 * time.Second).Element(`div.filter-panel`); err != nil {
			return nil, fmt.Errorf("筛选面板未出现: %w", err)
		}

		// 按可见文本匹配筛选项，避免页面结构变化造成固定索引误点。
		for _, filter := range allInternalFilters {
			if err := applyFilterByText(page, filter); err != nil {
				return nil, fmt.Errorf("应用筛选失败: %w", err)
			}
		}

		// 搜索页为 SPA，不能等待持续加载的页面完成；直接轮询结果状态。
		if err := waitForSearchResults(page); err != nil {
			return nil, err
		}
	}

	result := page.MustEval(`() => {
		if (window.__INITIAL_STATE__ &&
		    window.__INITIAL_STATE__.search &&
		    window.__INITIAL_STATE__.search.feeds) {
			const feeds = window.__INITIAL_STATE__.search.feeds;
			const feedsData = feeds.value !== undefined ? feeds.value : feeds._value;
			if (feedsData) {
				return JSON.stringify(feedsData);
			}
		}
		return "";
	}`).String()

	if result == "" {
		return nil, errors.ErrNoFeeds
	}

	var feeds []Feed
	if err := json.Unmarshal([]byte(result), &feeds); err != nil {
		return nil, fmt.Errorf("failed to unmarshal feeds: %w", err)
	}

	return feeds, nil
}

func makeSearchURL(keyword string) string {

	values := url.Values{}
	values.Set("keyword", keyword)
	values.Set("source", "web_explore_feed")

	//https://www.xiaohongshu.com/search_result?keyword=%25E7%258E%258B%25E5%25AD%2590&source=web_search_result_notes
	//https://www.xiaohongshu.com/search_result?keyword=%25E7%258E%258B%25E5%25AD%2590&source=web_explore_feed
	return fmt.Sprintf("https://www.xiaohongshu.com/search_result?%s", values.Encode())
}
