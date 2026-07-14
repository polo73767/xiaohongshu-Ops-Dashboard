/* Lightweight presentation helpers for the plain local workbench UI. */
(() => {
  const baseRender = window.render;
  const esc = value => String(value || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const stageLabel = {queued:'等待执行', connecting:'连接 MCP', opening_search:'打开搜索', applying_sort:'应用排序', reading_candidates:'读取候选', saving_note:'笔记入库', waiting_detail:'详情抓取间隔', fetching_detail:'读取图文详情', analyzing:'AI 分析与知识库入库', completed:'完成', failed:'失败'};
  window.render = function enhancedRender() {
    baseRender();
    const activeTab = document.querySelector('#nav .on')?.textContent;
    if (activeTab === '采集') {
      const panels = [...document.querySelectorAll('#page > .panel')];
      (window.state.tasks || []).forEach((task, index) => {
        const panel = panels[index + 1];
        if (!panel) return;
        const notes = (task.notes || []).map(note => `<li><b>${esc(note.title)}</b><span>${esc(note.author || '未知作者')}</span></li>`).join('') || '<li class="muted">尚未入库笔记</li>';
        panel.insertAdjacentHTML('beforeend', `<section class="pipeline"><div class="pipeline-head"><b>实时采集流程</b><span class="tag">${stageLabel[task.stage] || esc(task.stage)}</span></div>${task.sort_verified ? `<p>已验证排序：${esc(task.sort_verified)}</p>` : ''}<p>当前笔记：${esc(task.current_note || '等待浏览器返回结果')}</p>${task.last_error ? `<p class="warn">失败原因：${esc(task.last_error)}</p>` : ''}<ul class="note-cards">${notes}</ul></section>`);
      });
    }
    if (activeTab === '知识库') {
      const heading = document.querySelector('#page h2');
      if (heading) heading.insertAdjacentHTML('afterend', '<section class="panel"><b>知识库说明</b><p class="muted">“爆款分析”中的“采集洞察”来自已完成 AI 分析的笔记；其余条目为通用运营资料或你手工录入的资料。</p></section>');
      document.querySelectorAll('#page > .panel').forEach(panel => {
        const title = panel.querySelector('h3')?.textContent || '';
        if (title.startsWith('采集洞察：')) panel.classList.add('insight');
      });
    }
    if (activeTab === '草稿') {
      const knowledge = Object.fromEntries((window.state.knowledge || []).map(item => [item.id, item.title]));
      [...document.querySelectorAll('#page > .panel')].slice(1).forEach((panel, index) => {
        const draft = (window.state.drafts || [])[index];
        if (!draft) return;
        let ids = [];
        try { ids = JSON.parse(draft.sources || '[]'); } catch (_) {}
        const titles = ids.map(id => knowledge[id]).filter(Boolean);
        const label = draft.source_mode === 'fallback' ? '最近洞察兜底引用' : '直接命中引用';
        panel.insertAdjacentHTML('beforeend', `<p class="muted">${label}：${esc(titles.join('；') || '无')}</p>`);
      });
    }
  };
  const style = document.createElement('style');
  style.textContent = `.pipeline{border-top:1px solid #eee;margin-top:14px;padding-top:13px}.pipeline-head{display:flex;justify-content:space-between;gap:9px}.note-cards{list-style:none;padding:0;margin:8px 0;display:grid;gap:6px}.note-cards li{background:#fafafa;padding:8px;border-radius:7px;display:flex;justify-content:space-between;gap:10px;font-size:13px}.note-cards span{color:#777}.insight{border-left:4px solid #e34b63}`;
  document.head.appendChild(style);
})();
