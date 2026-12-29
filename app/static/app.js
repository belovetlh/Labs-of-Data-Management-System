/* 新豆瓣极简前端交互逻辑（纯原生 JavaScript + RESTful JSON API） */

const state = {
  currentUser: null,
  activeTab: "explore",
  explore: {
    category: "",
    tag: "",
    q: "",
    sort: "site_rating",
    order: "desc",
    page: 1,
    pageSize: 18,
  },
  lbCategory: "",
  currentWorkId: null,
  currentCollectionId: null,
  currentProfileUserId: null,
  authMode: "login",
  myCollectionsCache: [],
};

const CAT_LABELS = { movie: "电影", book: "图书", music: "音乐" };
const ROLE_LABELS = {
  director: "导演",
  actor: "主演",
  author: "作者",
  translator: "译者",
  performer: "表演者",
};

function statusLabelsFor(category) {
  if (category === "book") return { wish: "想读", doing: "在读", done: "读过" };
  if (category === "music") return { wish: "想听", doing: "在听", done: "听过" };
  return { wish: "想看", doing: "在看", done: "看过" };
}

function escapeHtml(val) {
  if (val === null || val === undefined) return "";
  return String(val)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return escapeHtml(isoStr);
  return d.toLocaleString("zh-CN", { hour12: false });
}

function renderStars(n) {
  if (!n) return "";
  const full = Math.round(Number(n));
  return "★".repeat(full) + "☆".repeat(Math.max(0, 5 - full));
}

let toastTimer = null;
function showToast(msg, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = isError ? "toast error" : "toast";
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3400);
}

async function apiFetch(url, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  };
  const resp = await fetch(url, opts);
  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    data = {};
  }
  if (!resp.ok) {
    let msg = "请求失败";
    if (data && data.detail) {
      if (typeof data.detail === "string") msg = data.detail;
      else if (Array.isArray(data.detail)) msg = data.detail.map((e) => e.msg).join("; ");
      else if (data.detail.message) msg = data.detail.message;
    }
    const err = new Error(msg);
    err.status = resp.status;
    err.payload = data;
    throw err;
  }
  return data;
}

/* ====================== 导航与登录会话 ====================== */

function switchView(viewName) {
  document.querySelectorAll(".view-section").forEach((s) => s.classList.add("hidden"));
  document.getElementById(`view-${viewName}`).classList.remove("hidden");

  document.querySelectorAll(".nav-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === viewName);
  });
  state.activeTab = viewName;
}

function renderAuthArea() {
  const box = document.getElementById("auth-area");
  const myNav = document.getElementById("nav-my-profile");
  if (state.currentUser) {
    myNav.style.display = "";
    box.innerHTML = `
      <span>你好，<strong>${escapeHtml(state.currentUser.nickname)}</strong> (@${escapeHtml(state.currentUser.username)})</span>
      <button class="btn btn-sm" id="btn-logout">退出</button>
    `;
    document.getElementById("btn-logout").onclick = async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
        state.currentUser = null;
        state.myCollectionsCache = [];
        renderAuthArea();
        showToast("已安全退出登录");
        if (state.currentWorkId && state.activeTab === "work-detail") {
          loadWorkDetail(state.currentWorkId);
        } else {
          switchView("explore");
          loadExploreWorks();
        }
      } catch (err) {
        showToast(err.message || "退出登录失败", true);
      }
    };
  } else {
    myNav.style.display = "none";
    box.innerHTML = `<button class="btn btn-primary btn-sm" id="btn-open-auth">登录 / 注册</button>`;
    document.getElementById("btn-open-auth").onclick = () => openAuthModal("login");
  }
}

function openAuthModal(mode = "login") {
  state.authMode = mode;
  document.getElementById("auth-modal").classList.remove("hidden");
  document.getElementById("auth-modal-title").textContent = mode === "login" ? "用户登录" : "注册新用户";
  document.getElementById("auth-submit-btn").textContent = mode === "login" ? "登录" : "注册并登录";
  document.getElementById("tab-login-btn").classList.toggle("active", mode === "login");
  document.getElementById("tab-register-btn").classList.toggle("active", mode === "register");
  document.getElementById("auth-nickname-group").classList.toggle("hidden", mode === "login");
  document.getElementById("auth-nickname").required = mode === "register";
}

async function refreshMyCollectionsCache() {
  if (!state.currentUser) {
    state.myCollectionsCache = [];
    return;
  }
  const res = await apiFetch(`/api/collections?user_id=${state.currentUser.id}`);
  state.myCollectionsCache = res.items || [];
}

/* ====================== 1. 作品广场 ====================== */

async function loadTagsBar() {
  const cat = state.explore.category;
  const url = cat ? `/api/tags?category=${encodeURIComponent(cat)}` : "/api/tags";
  const data = await apiFetch(url);
  const bar = document.getElementById("tag-bar");
  const chips = (data.items || []).slice(0, 28);
  bar.innerHTML =
    `<span class="muted">热门标签：</span>` +
    `<span class="tag-chip ${state.explore.tag === "" ? "active" : ""}" data-tag="">全部</span>` +
    chips
      .map(
        (t) =>
          `<span class="tag-chip ${state.explore.tag === t.name ? "active" : ""}" data-tag="${escapeHtml(t.name)}">${escapeHtml(t.name)} (${t.work_count})</span>`
      )
      .join("");

  bar.querySelectorAll(".tag-chip").forEach((chip) => {
    chip.onclick = () => {
      state.explore.tag = chip.dataset.tag;
      state.explore.page = 1;
      loadTagsBar();
      loadExploreWorks();
    };
  });
}

async function loadExploreWorks() {
  const p = new URLSearchParams();
  if (state.explore.category) p.set("category", state.explore.category);
  if (state.explore.tag) p.set("tag", state.explore.tag);
  if (state.explore.q) p.set("q", state.explore.q);
  p.set("sort", state.explore.sort);
  p.set("order", state.explore.order);
  p.set("page", String(state.explore.page));
  p.set("page_size", String(state.explore.pageSize));

  const data = await apiFetch(`/api/works?${p.toString()}`);
  document.getElementById("explore-meta").textContent = `共检索到 ${data.total} 部作品（当前第 ${data.page} 页）`;

  const grid = document.getElementById("works-grid");
  if (!data.items.length) {
    grid.innerHTML = `<div class="card muted">未找到符合筛选条件的作品。</div>`;
  } else {
    grid.innerHTML = data.items
      .map((w) => {
        const primaryCreators = (w.creators || [])
          .filter((c) => ["director", "author", "performer"].includes(c.role))
          .map((c) => c.name)
          .join(" / ");
        const siteScoreHtml =
          w.site_rating_count > 0 && w.site_avg_rating !== null
            ? `<span class="stars-amber">★ ${w.site_avg_rating.toFixed(2)}</span> <span class="muted">(${w.site_rating_count}人站内评分)</span>`
            : `<span class="muted">暂无站内评分</span>`;
        return `
          <div class="work-card">
            <div>
              <div class="work-card-header">
                <a class="work-title-link" data-work-id="${w.id}">${escapeHtml(w.title)}</a>
                <span class="badge badge-${escapeHtml(w.category)}">${CAT_LABELS[w.category] || w.category}</span>
              </div>
              ${w.alt_title ? `<div class="muted" style="font-size:12px;">${escapeHtml(w.alt_title)}</div>` : ""}
              <div class="muted" style="font-size:12px;margin-top:3px;">
                ${w.release_year} · ${escapeHtml(primaryCreators || "创作者详见详情")}
              </div>
              <div class="rating-line">
                ${siteScoreHtml}
                <span class="douban-ref">| 豆瓣参考 ${w.douban_rating.toFixed(1)}/10</span>
              </div>
              <div style="font-size:13px;color:#3d4a40;margin:6px 0;">${escapeHtml(w.summary_snippet || "")}</div>
            </div>
            <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:6px;">
              ${(w.tags || [])
                .slice(0, 5)
                .map((t) => `<span class="tag-chip" data-jump-tag="${escapeHtml(t)}">${escapeHtml(t)}</span>`)
                .join("")}
            </div>
          </div>
        `;
      })
      .join("");
  }

  grid.querySelectorAll(".work-title-link").forEach((el) => {
    el.onclick = () => openWorkDetail(Number(el.dataset.workId));
  });
  grid.querySelectorAll("[data-jump-tag]").forEach((el) => {
    el.onclick = () => {
      state.explore.tag = el.dataset.jumpTag;
      state.explore.page = 1;
      loadTagsBar();
      loadExploreWorks();
    };
  });

  const totalPages = Math.max(1, Math.ceil(data.total / state.explore.pageSize));
  const pag = document.getElementById("explore-pagination");
  pag.innerHTML = `
    <button class="btn btn-sm" id="prev-page-btn" ${state.explore.page <= 1 ? "disabled" : ""}>上一页</button>
    <span class="muted">第 ${state.explore.page} / ${totalPages} 页</span>
    <button class="btn btn-sm" id="next-page-btn" ${state.explore.page >= totalPages ? "disabled" : ""}>下一页</button>
  `;
  document.getElementById("prev-page-btn").onclick = () => {
    if (state.explore.page > 1) {
      state.explore.page -= 1;
      loadExploreWorks();
    }
  };
  document.getElementById("next-page-btn").onclick = () => {
    if (state.explore.page < totalPages) {
      state.explore.page += 1;
      loadExploreWorks();
    }
  };
}

/* ====================== 2. 作品详情与评价互动 ====================== */

async function openWorkDetail(workId) {
  state.currentWorkId = workId;
  switchView("work-detail");
  await loadWorkDetail(workId);
}

async function loadWorkDetail(workId) {
  if (state.currentUser) {
    await refreshMyCollectionsCache();
  }
  const data = await apiFetch(`/api/works/${workId}`);
  const w = data.work;
  const det = data.details || {};
  const dist = data.rating_distribution || { 1: 0, 2: 0, 3: 0, 4: 0, 5: 0 };
  const my = data.my_interaction || { status: null, rating: null, comment: null };
  const sLabels = statusLabelsFor(w.category);

  // 组装创作者按角色分组
  const creatorsByRole = {};
  (data.creators || []).forEach((c) => {
    creatorsByRole[c.role] = creatorsByRole[c.role] || [];
    creatorsByRole[c.role].push(c.disambiguation_note ? `${c.name}（${c.disambiguation_note}）` : c.name);
  });
  const creatorLines = Object.entries(creatorsByRole)
    .map(([role, names]) => `<div><strong>${ROLE_LABELS[role] || role}：</strong>${escapeHtml(names.join(" / "))}</div>`)
    .join("");

  // 品类特有字段
  let detailLines = "";
  if (w.category === "movie") {
    detailLines = `
      ${det.region ? `<div><strong>制片地区：</strong>${escapeHtml(det.region)}</div>` : ""}
      ${det.language ? `<div><strong>语言：</strong>${escapeHtml(det.language)}</div>` : ""}
      ${det.duration_text ? `<div><strong>片长：</strong>${escapeHtml(det.duration_text)}</div>` : ""}
    `;
  } else if (w.category === "book") {
    detailLines = `
      ${det.publisher ? `<div><strong>出版社：</strong>${escapeHtml(det.publisher)}</div>` : ""}
      ${det.pages ? `<div><strong>页数：</strong>${det.pages} 页</div>` : ""}
      ${det.binding ? `<div><strong>装帧：</strong>${escapeHtml(det.binding)}</div>` : ""}
      ${det.isbn ? `<div><strong>ISBN：</strong>${escapeHtml(det.isbn)}</div>` : ""}
    `;
  } else if (w.category === "music") {
    detailLines = `
      ${det.genre ? `<div><strong>流派：</strong>${escapeHtml(det.genre)}</div>` : ""}
      ${det.album_type ? `<div><strong>专辑类型：</strong>${escapeHtml(det.album_type)}</div>` : ""}
      ${det.medium ? `<div><strong>介质：</strong>${escapeHtml(det.medium)}</div>` : ""}
      ${det.publisher ? `<div><strong>出版者：</strong>${escapeHtml(det.publisher)}</div>` : ""}
    `;
  }

  // 五星分布横条
  const totalCount = w.site_rating_count || 0;
  const distBarsHtml = [5, 4, 3, 2, 1]
    .map((star) => {
      const cnt = dist[String(star)] || 0;
      const pct = totalCount > 0 ? Math.round((cnt / totalCount) * 100) : 0;
      return `
        <div class="dist-row">
          <span style="width:32px;">${star} 星</span>
          <div class="dist-bar-bg"><div class="dist-bar-fill" style="width:${pct}%"></div></div>
          <span style="width:74px;text-align:right;">${cnt}人 (${pct}%)</span>
        </div>
      `;
    })
    .join("");

  // 发行时间展示：电影若存在跨年重映记录，同时标明原首映年份与豆瓣上映记录
  const rawDateText = w.release_date_text || "";
  const firstDateYearMatch = rawDateText.match(/(1\d{3}|20\d{2})/);
  const releaseDateHtml =
    w.category === "movie" &&
    rawDateText &&
    firstDateYearMatch &&
    Number(firstDateYearMatch[1]) !== Number(w.release_year)
      ? `<div><strong>首映年份：</strong>${w.release_year}（豆瓣上映记录：${escapeHtml(rawDateText)}）</div>`
      : `<div><strong>发行时间：</strong>${escapeHtml(rawDateText || String(w.release_year))}</div>`;

  const container = document.getElementById("work-detail-container");
  container.innerHTML = `
    <div class="card">
      <div class="detail-top">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="badge badge-${escapeHtml(w.category)}">${CAT_LABELS[w.category]}</span>
            <h2 style="margin:0;">${escapeHtml(w.title)}</h2>
            <span class="muted">(${w.release_year})</span>
          </div>
          ${w.alt_title ? `<div class="muted" style="margin-top:4px;">原名 / 副标题：${escapeHtml(w.alt_title)}</div>` : ""}
          <div style="margin-top:10px;font-size:14px;">
            ${releaseDateHtml}
            ${creatorLines}
            ${detailLines}
          </div>
          <div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <strong>标签：</strong>
            ${(data.tags || [])
              .map((t) => `<span class="tag-chip" data-detail-tag="${escapeHtml(t.name)}">${escapeHtml(t.name)}</span>`)
              .join("")}
          </div>
        </div>

        <div class="stats-box">
          <div style="font-size:13px;font-weight:600;color:var(--green);">站内用户评分统计（1~5 星制）</div>
          ${
            totalCount > 0 && w.site_avg_rating !== null
              ? `<div style="display:flex;align-items:baseline;gap:10px;margin:6px 0;">
                   <span class="big-score">${w.site_avg_rating.toFixed(2)}</span>
                   <span class="muted">/ 5.00（共 ${totalCount} 人评分）</span>
                 </div>`
              : `<div class="muted" style="margin:10px 0;">暂无站内评分</div>`
          }
          <div>${distBarsHtml}</div>
          <div style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--border);font-size:12px;" class="muted">
            豆瓣原站静态参考分：<strong>${w.douban_rating.toFixed(1)} / 10</strong>（${w.douban_rating_count} 人评价，独立展示不混入站内统计）
          </div>
        </div>
      </div>

      <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);">
        <h3 style="margin:0 0 6px;font-size:16px;">内容简介</h3>
        <div style="white-space:pre-line;font-size:14px;">${escapeHtml(w.summary)}</div>
      </div>
    </div>

    <!-- 用户状态标记、评分短评与收入豆列操作面板 -->
    <div class="card">
      <h3 style="margin:0 0 10px;font-size:16px;">我的标记、评分与短评</h3>
      ${
        !state.currentUser
          ? `<div class="muted">请先 <button class="btn btn-primary btn-sm" id="detail-login-btn">登录 / 注册</button> 后标记状态、参与评分短评或收入豆列。</div>`
          : `
            <!-- 状态标记（独立于评分） -->
            <div class="sub-card">
              <div class="btn-row">
                <strong>状态标记（独立于评分）：</strong>
                ${["wish", "doing", "done"]
                  .map(
                    (st) =>
                      `<button class="pill ${my.status === st ? "active" : ""}" data-set-status="${st}">${sLabels[st]}</button>`
                  )
                  .join("")}
                ${my.status ? `<button class="btn btn-sm btn-danger" id="btn-clear-status">取消状态标记</button>` : ""}
              </div>
            </div>

            <!-- 星级评分与短评（先评星、后短评） -->
            <div class="sub-card">
              <div style="margin-bottom:8px;">
                <strong>1. 我的星级评分（1~5 星整数）：</strong>
                ${
                  my.rating
                    ? `<span class="stars-amber">当前已评 ${my.rating} 星 (${renderStars(my.rating)})</span>`
                    : `<span class="muted">尚未评分（发表短评前须先选择星级评分）</span>`
                }
              </div>
              <div class="btn-row" style="margin-bottom:10px;">
                <select id="my-rating-select" style="width:150px;">
                  ${[5, 4, 3, 2, 1]
                    .map(
                      (s) =>
                        `<option value="${s}" ${(my.rating || 5) === s ? "selected" : ""}>${s} 星 (${renderStars(s)})</option>`
                    )
                    .join("")}
                </select>
                ${
                  !my.rating
                    ? `
                      <label style="font-size:13px;display:flex;align-items:center;gap:4px;">
                        <input type="checkbox" id="chk-mark-done" /> 同时标记为“${sLabels.done}”
                      </label>
                      <button class="btn btn-primary" id="btn-submit-new-rating">提交评分（可含下方短评）</button>
                    `
                    : `
                      <button class="btn btn-primary" id="btn-update-rating">保存修改星级</button>
                      <button class="btn btn-danger" id="btn-delete-rating">删除评分</button>
                    `
                }
              </div>

              <div style="margin-top:10px;padding-top:10px;border-top:1px dashed var(--border);">
                <strong>2. 我的短评（选填，可单独修改或单独删除而保留星级评分）：</strong>
                <textarea id="my-comment-input" rows="3" maxlength="2000" style="display:block;width:100%;margin-top:6px;" placeholder="写下您的短评感受...">${escapeHtml(
                  my.comment ? my.comment.content : ""
                )}</textarea>
                <div class="btn-row" style="margin-top:6px;">
                  ${
                    my.rating && !my.comment
                      ? `<button class="btn btn-primary" id="btn-create-comment">补充发表短评</button>`
                      : ""
                  }
                  ${
                    my.comment
                      ? `
                        <button class="btn btn-primary" id="btn-update-comment" data-cid="${my.comment.id}">保存修改短评</button>
                        <button class="btn btn-danger" id="btn-delete-comment" data-cid="${my.comment.id}">单独删除短评</button>
                      `
                      : ""
                  }
                </div>
              </div>
            </div>

            <!-- 收入我的豆列 -->
            <div class="sub-card">
              <strong>收入我的豆列：</strong>
              ${
                !state.myCollectionsCache.length
                  ? `<span class="muted">您还没有创建豆列，可前往“豆列广场”新建豆列后再添加作品。</span>`
                  : `
                    <div class="btn-row" style="margin-top:6px;">
                      <select id="add-to-col-select" style="max-width:240px;">
                        ${state.myCollectionsCache
                          .map((c) => `<option value="${c.id}">${escapeHtml(c.title)} (${c.item_count}部)</option>`)
                          .join("")}
                      </select>
                      <input type="text" id="add-to-col-rec" placeholder="填写推荐语（选填）" style="flex:1;min-width:180px;" />
                      <button class="btn btn-primary" id="btn-add-to-col">添加至豆列</button>
                    </div>
                  `
              }
            </div>
          `
      }
    </div>

    <!-- 全部短评列表 -->
    <div class="card">
      <h3 style="margin:0 0 8px;font-size:16px;">用户短评（共 ${data.comments.length} 条）</h3>
      ${
        !data.comments.length
          ? `<div class="muted">暂无用户短评。</div>`
          : data.comments
              .map(
                (c) => `
                <div class="comment-item">
                  <div class="comment-header">
                    <div>
                      <span class="user-link" data-uid="${c.user_id}">${escapeHtml(c.nickname)}</span>
                      <span class="badge ${c.is_seed_user ? "badge-seed" : "badge-user"}">${
                  c.is_seed_user ? "豆瓣历史样本" : "站内用户"
                }</span>
                      <span class="stars-amber" style="margin-left:6px;">${renderStars(c.rating)} (${c.rating}星)</span>
                      <span class="muted" style="margin-left:8px;">${formatTime(c.created_at)}</span>
                    </div>
                    <div>
                      <button class="btn btn-sm ${c.liked_by_me ? "btn-primary" : ""}" data-like-cid="${c.id}" data-liked="${
                  c.liked_by_me ? "1" : "0"
                }">
                        👍 有用 (${c.like_count})
                      </button>
                    </div>
                  </div>
                  <div style="margin-top:6px;font-size:14px;white-space:pre-line;">${escapeHtml(c.content)}</div>
                </div>
              `
              )
              .join("")
      }
    </div>
  `;

  // 绑定标签跳转
  container.querySelectorAll("[data-detail-tag]").forEach((el) => {
    el.onclick = () => {
      state.explore.category = w.category;
      state.explore.tag = el.dataset.detailTag;
      state.explore.page = 1;
      syncExploreCatPills();
      switchView("explore");
      loadTagsBar();
      loadExploreWorks();
    };
  });

  // 绑定评论者主页点击
  container.querySelectorAll(".user-link").forEach((el) => {
    el.onclick = () => openUserProfile(Number(el.dataset.uid));
  });

  // 绑定点赞 / 取消点赞
  container.querySelectorAll("[data-like-cid]").forEach((btn) => {
    btn.onclick = async () => {
      if (!state.currentUser) {
        openAuthModal("login");
        return;
      }
      const cid = Number(btn.dataset.likeCid);
      const liked = btn.dataset.liked === "1";
      try {
        if (liked) {
          await apiFetch(`/api/comments/${cid}/likes`, { method: "DELETE" });
          showToast("已取消点赞");
        } else {
          await apiFetch(`/api/comments/${cid}/likes`, { method: "POST" });
          showToast("点赞成功");
        }
        loadWorkDetail(workId);
      } catch (err) {
        showToast(err.message, true);
      }
    };
  });

  const detailLoginBtn = document.getElementById("detail-login-btn");
  if (detailLoginBtn) detailLoginBtn.onclick = () => openAuthModal("login");

  if (state.currentUser) {
    // 状态按钮
    container.querySelectorAll("[data-set-status]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiFetch(`/api/works/${workId}/status`, {
            method: "PUT",
            body: JSON.stringify({ status: btn.dataset.setStatus }),
          });
          showToast("状态标记已更新");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    });

    const clearStatusBtn = document.getElementById("btn-clear-status");
    if (clearStatusBtn) {
      clearStatusBtn.onclick = async () => {
        try {
          await apiFetch(`/api/works/${workId}/status`, { method: "DELETE" });
          showToast("已取消状态标记");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const submitNewRatingBtn = document.getElementById("btn-submit-new-rating");
    if (submitNewRatingBtn) {
      submitNewRatingBtn.onclick = async () => {
        const ratingVal = Number(document.getElementById("my-rating-select").value);
        const commentRaw = document.getElementById("my-comment-input").value.trim();
        const markDone = document.getElementById("chk-mark-done").checked;
        try {
          await apiFetch(`/api/works/${workId}/ratings`, {
            method: "POST",
            body: JSON.stringify({
              rating: ratingVal,
              comment: commentRaw ? commentRaw : null,
              mark_done: markDone,
            }),
          });
          showToast("评分提交成功！");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const updateRatingBtn = document.getElementById("btn-update-rating");
    if (updateRatingBtn) {
      updateRatingBtn.onclick = async () => {
        const ratingVal = Number(document.getElementById("my-rating-select").value);
        try {
          await apiFetch(`/api/works/${workId}/ratings`, {
            method: "PUT",
            body: JSON.stringify({ rating: ratingVal }),
          });
          showToast("星级评分已更新");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const deleteRatingBtn = document.getElementById("btn-delete-rating");
    if (deleteRatingBtn) {
      deleteRatingBtn.onclick = async () => {
        if (!confirm("确认删除您的星级评分吗？注：若您已发表短评，短评及其获赞将随评分一并级联删除。")) return;
        try {
          await apiFetch(`/api/works/${workId}/ratings`, { method: "DELETE" });
          showToast("评分已删除");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const createCommentBtn = document.getElementById("btn-create-comment");
    if (createCommentBtn) {
      createCommentBtn.onclick = async () => {
        const content = document.getElementById("my-comment-input").value;
        try {
          await apiFetch(`/api/works/${workId}/comments`, {
            method: "POST",
            body: JSON.stringify({ content }),
          });
          showToast("短评发表成功");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const updateCommentBtn = document.getElementById("btn-update-comment");
    if (updateCommentBtn) {
      updateCommentBtn.onclick = async () => {
        const cid = Number(updateCommentBtn.dataset.cid);
        const content = document.getElementById("my-comment-input").value;
        try {
          await apiFetch(`/api/comments/${cid}`, {
            method: "PUT",
            body: JSON.stringify({ content }),
          });
          showToast("短评正文已更新");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const deleteCommentBtn = document.getElementById("btn-delete-comment");
    if (deleteCommentBtn) {
      deleteCommentBtn.onclick = async () => {
        if (!confirm("确认单独删除短评吗？（您的星级评分将保留）")) return;
        const cid = Number(deleteCommentBtn.dataset.cid);
        try {
          await apiFetch(`/api/comments/${cid}`, { method: "DELETE" });
          showToast("短评已单独删除，星级评分保留");
          loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }

    const addToColBtn = document.getElementById("btn-add-to-col");
    if (addToColBtn) {
      addToColBtn.onclick = async () => {
        const colId = Number(document.getElementById("add-to-col-select").value);
        const rec = document.getElementById("add-to-col-rec").value;
        try {
          await apiFetch(`/api/collections/${colId}/items`, {
            method: "POST",
            body: JSON.stringify({ work_id: workId, recommendation: rec || null }),
          });
          showToast("已成功添加至豆列");
          await loadWorkDetail(workId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    }
  }
}

/* ====================== 3. 站内高分榜 ====================== */

async function loadLeaderboard() {
  const url = state.lbCategory
    ? `/api/works/leaderboard?category=${encodeURIComponent(state.lbCategory)}&limit=30`
    : `/api/works/leaderboard?limit=30`;
  const data = await apiFetch(url);
  const box = document.getElementById("leaderboard-list");
  if (!data.items.length) {
    box.innerHTML = `<div class="muted">当前分类暂无已获站内评分的作品。</div>`;
    return;
  }
  box.innerHTML = data.items
    .map(
      (w) => `
      <div class="lb-row">
        <div style="display:flex;align-items:center;gap:12px;">
          <span class="lb-rank">#${w.rank}</span>
          <div>
            <div>
              <a class="work-title-link" data-lb-wid="${w.id}">${escapeHtml(w.title)}</a>
              <span class="badge badge-${escapeHtml(w.category)}" style="margin-left:6px;">${CAT_LABELS[w.category]}</span>
              <span class="muted">(${w.release_year})</span>
            </div>
            <div class="muted" style="font-size:12px;">标签：${escapeHtml((w.tags || []).slice(0, 5).join(" / "))}</div>
          </div>
        </div>
        <div style="text-align:right;">
          <div class="stars-amber" style="font-size:16px;">★ ${w.site_avg_rating.toFixed(2)} <span class="muted" style="font-weight:400;font-size:12px;">(${w.site_rating_count}人站内评分)</span></div>
          <div class="douban-ref">豆瓣参考：${w.douban_rating.toFixed(1)} / 10</div>
        </div>
      </div>
    `
    )
    .join("");

  box.querySelectorAll("[data-lb-wid]").forEach((el) => {
    el.onclick = () => openWorkDetail(Number(el.dataset.lbWid));
  });
}

/* ====================== 4. 豆列广场与豆列详情 ====================== */

async function loadCollectionsList() {
  state.currentCollectionId = null;
  document.getElementById("collections-list-panel").classList.remove("hidden");
  document.getElementById("collection-detail-panel").classList.add("hidden");

  const data = await apiFetch("/api/collections?limit=50");
  const grid = document.getElementById("collections-grid");
  if (!data.items.length) {
    grid.innerHTML = `<div class="muted">目前还没有豆列，快来创建第一个豆列吧！</div>`;
    return;
  }
  grid.innerHTML = data.items
    .map(
      (c) => `
      <div class="sub-card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;">
          <a class="work-title-link" data-col-id="${c.id}">${escapeHtml(c.title)}</a>
          <span class="badge badge-book">${c.item_count} 部作品</span>
        </div>
        <div class="muted" style="font-size:12px;margin:4px 0;">
          创建者：<span class="user-link" data-col-uid="${c.user_id}">${escapeHtml(c.nickname)}</span> · 更新于 ${formatTime(
        c.updated_at
      )}
        </div>
        <div style="font-size:13px;">${escapeHtml(c.description || "暂无豆列简介")}</div>
      </div>
    `
    )
    .join("");

  grid.querySelectorAll("[data-col-id]").forEach((el) => {
    el.onclick = () => openCollectionDetail(Number(el.dataset.colId));
  });
  grid.querySelectorAll("[data-col-uid]").forEach((el) => {
    el.onclick = () => openUserProfile(Number(el.dataset.colUid));
  });
}

async function openCollectionDetail(collectionId) {
  state.currentCollectionId = collectionId;
  switchView("collections");
  document.getElementById("collections-list-panel").classList.add("hidden");
  document.getElementById("collection-detail-panel").classList.remove("hidden");

  const data = await apiFetch(`/api/collections/${collectionId}`);
  if (state.activeTab !== "collections" || state.currentCollectionId !== collectionId) return;
  const col = data.collection;
  const isOwner = state.currentUser && state.currentUser.id === col.user_id;
  const box = document.getElementById("collection-detail-container");

  box.innerHTML = `
    <div class="section-header">
      <div>
        <h2>${escapeHtml(col.title)}</h2>
        <div class="muted">
          创建者：<span class="user-link" id="col-owner-link">${escapeHtml(col.nickname)}</span>
          · 创建于 ${formatTime(col.created_at)} · 最近更新 ${formatTime(col.updated_at)}
        </div>
        <p style="margin:8px 0 0;">${escapeHtml(col.description || "暂无简介")}</p>
      </div>
      ${
        isOwner
          ? `<div class="btn-row">
               <button class="btn btn-sm" id="btn-edit-col-meta">编辑豆列信息</button>
               <button class="btn btn-sm btn-danger" id="btn-delete-col">删除整个豆列</button>
             </div>`
          : ""
      }
    </div>

    ${
      isOwner
        ? `
          <form id="edit-col-form" class="sub-card hidden">
            <div class="form-group">
              <label>豆列标题 *</label>
              <input type="text" id="edit-col-title" value="${escapeHtml(col.title)}" required maxlength="150" />
            </div>
            <div class="form-group">
              <label>豆列简介</label>
              <textarea id="edit-col-desc" rows="2">${escapeHtml(col.description || "")}</textarea>
            </div>
            <button type="submit" class="btn btn-primary btn-sm">保存修改</button>
          </form>
        `
        : ""
    }

    <h3 style="font-size:16px;margin-top:16px;">收录作品（共 ${data.items.length} 部）</h3>
    ${
      !data.items.length
        ? `<div class="muted">该豆列暂未添加作品（可在任意作品详情页点击“添加至豆列”）。</div>`
        : data.items
            .map(
              (it) => `
              <div class="comment-item">
                <div class="comment-header">
                  <div>
                    <span class="badge badge-${escapeHtml(it.category)}">${CAT_LABELS[it.category]}</span>
                    <a class="work-title-link" data-col-wid="${it.work_id}" style="margin-left:6px;">${escapeHtml(it.title)}</a>
                    <span class="muted">(${it.release_year})</span>
                    ${
                      it.site_avg_rating !== null
                        ? `<span class="stars-amber" style="margin-left:8px;">★ ${it.site_avg_rating.toFixed(2)}</span>`
                        : ""
                    }
                  </div>
                  ${
                    isOwner
                      ? `<div class="btn-row">
                           <button class="btn btn-sm" data-edit-rec-wid="${it.work_id}" data-old-rec="${escapeHtml(
                          it.recommendation || ""
                        )}">编辑推荐语</button>
                           <button class="btn btn-sm btn-danger" data-rm-wid="${it.work_id}">移除</button>
                         </div>`
                      : ""
                  }
                </div>
                <div style="margin-top:6px;font-size:13px;color:#344a38;">
                  <strong>推荐语：</strong>${escapeHtml(it.recommendation || "（未填写推荐语）")}
                </div>
              </div>
            `
            )
            .join("")
    }
  `;

  document.getElementById("col-owner-link").onclick = () => openUserProfile(col.user_id);
  box.querySelectorAll("[data-col-wid]").forEach((el) => {
    el.onclick = () => openWorkDetail(Number(el.dataset.colWid));
  });

  if (isOwner) {
    document.getElementById("btn-edit-col-meta").onclick = () => {
      document.getElementById("edit-col-form").classList.toggle("hidden");
    };
    document.getElementById("edit-col-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        await apiFetch(`/api/collections/${collectionId}`, {
          method: "PUT",
          body: JSON.stringify({
            title: document.getElementById("edit-col-title").value,
            description: document.getElementById("edit-col-desc").value || null,
          }),
        });
        showToast("豆列信息已更新");
        openCollectionDetail(collectionId);
      } catch (err) {
        showToast(err.message, true);
      }
    };
    document.getElementById("btn-delete-col").onclick = async () => {
      if (!confirm("确认删除该豆列及其全部收录条目吗？")) return;
      try {
        await apiFetch(`/api/collections/${collectionId}`, { method: "DELETE" });
        showToast("豆列已删除");
        loadCollectionsList();
      } catch (err) {
        showToast(err.message, true);
      }
    };

    box.querySelectorAll("[data-edit-rec-wid]").forEach((btn) => {
      btn.onclick = async () => {
        const wid = Number(btn.dataset.editRecWid);
        const nextRec = prompt("修改作品推荐语（留空则清除推荐语）：", btn.dataset.oldRec || "");
        if (nextRec === null) return;
        try {
          await apiFetch(`/api/collections/${collectionId}/items/${wid}`, {
            method: "PUT",
            body: JSON.stringify({ recommendation: nextRec || null }),
          });
          showToast("推荐语已更新");
          openCollectionDetail(collectionId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    });

    box.querySelectorAll("[data-rm-wid]").forEach((btn) => {
      btn.onclick = async () => {
        const wid = Number(btn.dataset.rmWid);
        try {
          await apiFetch(`/api/collections/${collectionId}/items/${wid}`, { method: "DELETE" });
          showToast("已从豆列移除");
          openCollectionDetail(collectionId);
        } catch (err) {
          showToast(err.message, true);
        }
      };
    });
  }
}

/* ====================== 5. 关注与动态 ====================== */

async function loadCommunityView() {
  const feedBox = document.getElementById("feed-container");
  if (!state.currentUser) {
    feedBox.innerHTML = `<div class="muted">登录后即可关注其他用户并查看他们的评分与短评动态。</div>`;
  } else {
    const feedData = await apiFetch("/api/feed?page=1&page_size=30");
    if (!feedData.items.length) {
      feedBox.innerHTML = `<div class="muted">暂无动态，快去右侧关注几位活跃用户吧！</div>`;
    } else {
      feedBox.innerHTML = feedData.items
        .map(
          (f) => `
          <div class="comment-item">
            <div class="comment-header">
              <div>
                <span class="user-link" data-feed-uid="${f.user_id}">${escapeHtml(f.nickname)}</span>
                评价了
                <span class="badge badge-${escapeHtml(f.category)}">${CAT_LABELS[f.category]}</span>
                <a class="work-title-link" data-feed-wid="${f.work_id}">${escapeHtml(f.work_title)}</a>
                <span class="stars-amber" style="margin-left:6px;">${renderStars(f.rating)} (${f.rating}星)</span>
              </div>
              <span class="muted">${formatTime(f.activity_at)}</span>
            </div>
            ${
              f.comment_content
                ? `<div style="margin-top:6px;font-size:14px;">${escapeHtml(f.comment_content)}</div>`
                : `<div class="muted" style="margin-top:4px;font-size:12px;">（仅提交了星级评分）</div>`
            }
          </div>
        `
        )
        .join("");

      feedBox.querySelectorAll("[data-feed-uid]").forEach((el) => {
        el.onclick = () => openUserProfile(Number(el.dataset.feedUid));
      });
      feedBox.querySelectorAll("[data-feed-wid]").forEach((el) => {
        el.onclick = () => openWorkDetail(Number(el.dataset.feedWid));
      });
    }
  }

  const usersData = await apiFetch("/api/users?limit=25");
  const uBox = document.getElementById("active-users-list");
  uBox.innerHTML = (usersData.items || [])
    .map((u) => {
      const isSelf = state.currentUser && state.currentUser.id === u.id;
      return `
        <div class="comment-item" style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <div>
            <span class="user-link" data-act-uid="${u.id}">${escapeHtml(u.nickname)}</span>
            <span class="badge ${u.is_seed_user ? "badge-seed" : "badge-user"}">${u.is_seed_user ? "样本评论者" : "注册用户"}</span>
            <div class="muted" style="font-size:12px;">${u.review_count} 条评价 · ${u.followers_count} 位粉丝</div>
          </div>
          ${
            !isSelf
              ? `<button class="btn btn-sm ${u.is_following ? "" : "btn-primary"}" data-follow-uid="${u.id}" data-following="${
                  u.is_following ? "1" : "0"
                }">${u.is_following ? "已关注 (取消)" : "+ 关注"}</button>`
              : `<span class="muted">我自己</span>`
          }
        </div>
      `;
    })
    .join("");

  uBox.querySelectorAll("[data-act-uid]").forEach((el) => {
    el.onclick = () => openUserProfile(Number(el.dataset.actUid));
  });
  uBox.querySelectorAll("[data-follow-uid]").forEach((btn) => {
    btn.onclick = async () => {
      if (!state.currentUser) {
        openAuthModal("login");
        return;
      }
      const targetId = Number(btn.dataset.followUid);
      const isFollowing = btn.dataset.following === "1";
      try {
        if (isFollowing) {
          await apiFetch(`/api/users/${targetId}/follow`, { method: "DELETE" });
          showToast("已取消关注");
        } else {
          await apiFetch(`/api/users/${targetId}/follow`, { method: "POST" });
          showToast("关注成功");
        }
        loadCommunityView();
      } catch (err) {
        showToast(err.message, true);
      }
    };
  });
}

/* ====================== 6. 用户主页 / 个人记录 ====================== */

async function openUserProfile(userId) {
  state.currentProfileUserId = userId;
  switchView("profile");
  const data = await apiFetch(`/api/users/${userId}/profile`);
  const u = data.user;
  const soc = data.social;
  const isSelf = state.currentUser && state.currentUser.id === u.id;

  const [followingRes, followersRes] = await Promise.all([
    apiFetch(`/api/users/${userId}/following`),
    apiFetch(`/api/users/${userId}/followers`),
  ]);
  if (state.activeTab !== "profile" || state.currentProfileUserId !== userId) return;

  const box = document.getElementById("profile-container");
  box.innerHTML = `
    <div class="card">
      <div class="section-header">
        <div>
          <h2>${escapeHtml(u.nickname)} <span class="muted" style="font-size:14px;font-weight:400;">(@${escapeHtml(u.username)})</span></h2>
          <div class="muted">
            <span class="badge ${u.is_seed_user ? "badge-seed" : "badge-user"}">${u.is_seed_user ? "豆瓣历史样本用户" : "站内注册用户"}</span>
            · 加入时间：${formatTime(u.created_at)}
            · 关注 <strong>${soc.following_count}</strong> 人 · 粉丝 <strong>${soc.followers_count}</strong> 人
          </div>
        </div>
        ${
          !isSelf
            ? `<button class="btn ${soc.is_following ? "" : "btn-primary"}" id="profile-follow-btn">
                 ${soc.is_following ? "已关注（点击取消）" : "+ 关注此用户"}
               </button>`
            : ""
        }
      </div>

      <div class="two-col" style="margin-top:10px;">
        <div class="sub-card">
          <strong>关注列表 (${followingRes.items.length})：</strong>
          <div style="margin-top:6px;display:flex;gap:8px;flex-wrap:wrap;">
            ${
              !followingRes.items.length
                ? `<span class="muted">暂无关注</span>`
                : followingRes.items
                    .map((f) => `<span class="user-link" data-prof-uid="${f.id}">${escapeHtml(f.nickname)}</span>`)
                    .join(" · ")
            }
          </div>
        </div>
        <div class="sub-card">
          <strong>粉丝列表 (${followersRes.items.length})：</strong>
          <div style="margin-top:6px;display:flex;gap:8px;flex-wrap:wrap;">
            ${
              !followersRes.items.length
                ? `<span class="muted">暂无粉丝</span>`
                : followersRes.items
                    .map((f) => `<span class="user-link" data-prof-uid="${f.id}">${escapeHtml(f.nickname)}</span>`)
                    .join(" · ")
            }
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <h3 style="margin:0 0 10px;">📌 标记过的作品状态（共 ${data.statuses.length} 部）</h3>
      ${
        !data.statuses.length
          ? `<div class="muted">暂无作品状态标记记录。</div>`
          : `<div style="display:flex;gap:8px;flex-wrap:wrap;">` +
            data.statuses
              .map((s) => {
                const lbl = statusLabelsFor(s.category)[s.status] || s.status;
                return `<span class="sub-card" style="margin:0;padding:8px 12px;">
                  <span class="badge badge-${escapeHtml(s.category)}">${lbl}</span>
                  <a class="work-title-link" data-prof-wid="${s.work_id}" style="font-size:14px;margin-left:4px;">${escapeHtml(
                  s.title
                )}</a>
                </span>`;
              })
              .join("") +
            `</div>`
      }
    </div>

    <div class="card">
      <h3 style="margin:0 0 10px;">⭐ 发表过的评分与短评（共 ${data.reviews.length} 条）</h3>
      ${
        !data.reviews.length
          ? `<div class="muted">暂无评分与短评记录。</div>`
          : data.reviews
              .map(
                (r) => `
                <div class="comment-item">
                  <div class="comment-header">
                    <div>
                      <span class="badge badge-${escapeHtml(r.category)}">${CAT_LABELS[r.category]}</span>
                      <a class="work-title-link" data-prof-wid="${r.work_id}" style="margin-left:6px;">${escapeHtml(r.title)}</a>
                      <span class="stars-amber" style="margin-left:8px;">${renderStars(r.rating)} (${r.rating}星)</span>
                    </div>
                    <span class="muted">${formatTime(r.comment_created_at || r.rating_created_at)}</span>
                  </div>
                  ${
                    r.comment_content
                      ? `<div style="margin-top:6px;font-size:14px;">${escapeHtml(r.comment_content)} <span class="muted">(👍 ${r.like_count})</span></div>`
                      : `<div class="muted" style="margin-top:4px;font-size:12px;">（仅评分，未附文字短评）</div>`
                  }
                </div>
              `
              )
              .join("")
      }
    </div>

    <div class="card">
      <h3 style="margin:0 0 10px;">🗂️ 创建的豆列（共 ${data.collections.length} 个）</h3>
      ${
        !data.collections.length
          ? `<div class="muted">暂未创建豆列。</div>`
          : data.collections
              .map(
                (c) => `
                <div class="comment-item">
                  <a class="work-title-link" data-prof-colid="${c.id}">${escapeHtml(c.title)}</a>
                  <span class="muted" style="margin-left:8px;">(${c.item_count} 部作品) · ${escapeHtml(c.description || "")}</span>
                </div>
              `
              )
              .join("")
      }
    </div>
  `;

  const followBtn = document.getElementById("profile-follow-btn");
  if (followBtn) {
    followBtn.onclick = async () => {
      if (!state.currentUser) {
        openAuthModal("login");
        return;
      }
      try {
        if (soc.is_following) {
          await apiFetch(`/api/users/${userId}/follow`, { method: "DELETE" });
          showToast("已取消关注");
        } else {
          await apiFetch(`/api/users/${userId}/follow`, { method: "POST" });
          showToast("关注成功");
        }
        openUserProfile(userId);
      } catch (err) {
        showToast(err.message, true);
      }
    };
  }

  box.querySelectorAll("[data-prof-uid]").forEach((el) => {
    el.onclick = () => openUserProfile(Number(el.dataset.profUid));
  });
  box.querySelectorAll("[data-prof-wid]").forEach((el) => {
    el.onclick = () => openWorkDetail(Number(el.dataset.profWid));
  });
  box.querySelectorAll("[data-prof-colid]").forEach((el) => {
    el.onclick = () => openCollectionDetail(Number(el.dataset.profColid));
  });
}

/* ====================== 事件初始化 ====================== */

function syncExploreCatPills() {
  document.querySelectorAll("#explore-cat-pills .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.cat === state.explore.category);
  });
}

async function initApp() {
  // 顶部导航切换
  document.getElementById("nav-brand").onclick = () => {
    switchView("explore");
    loadExploreWorks();
  };

  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.onclick = () => {
      const tab = btn.dataset.tab;
      if (tab === "profile") {
        if (state.currentUser) openUserProfile(state.currentUser.id);
        return;
      }
      switchView(tab);
      if (tab === "explore") loadExploreWorks();
      if (tab === "leaderboard") loadLeaderboard();
      if (tab === "collections") loadCollectionsList();
      if (tab === "community") loadCommunityView();
    };
  });

  document.getElementById("back-to-explore-btn").onclick = () => {
    switchView("explore");
    loadExploreWorks();
  };
  document.getElementById("back-to-collections-btn").onclick = () => loadCollectionsList();

  // 广场筛选与搜索
  document.querySelectorAll("#explore-cat-pills .pill").forEach((btn) => {
    btn.onclick = () => {
      state.explore.category = btn.dataset.cat;
      state.explore.tag = "";
      state.explore.page = 1;
      syncExploreCatPills();
      loadTagsBar();
      loadExploreWorks();
    };
  });

  document.getElementById("search-btn").onclick = () => {
    state.explore.q = document.getElementById("search-input").value.trim();
    state.explore.page = 1;
    loadExploreWorks();
  };
  document.getElementById("search-input").onkeydown = (e) => {
    if (e.key === "Enter") document.getElementById("search-btn").click();
  };
  document.getElementById("reset-filter-btn").onclick = () => {
    state.explore = { ...state.explore, category: "", tag: "", q: "", sort: "site_rating", order: "desc", page: 1 };
    document.getElementById("search-input").value = "";
    document.getElementById("sort-select").value = "site_rating:desc";
    syncExploreCatPills();
    loadTagsBar();
    loadExploreWorks();
  };
  document.getElementById("sort-select").onchange = (e) => {
    const [sort, order] = e.target.value.split(":");
    state.explore.sort = sort;
    state.explore.order = order;
    state.explore.page = 1;
    loadExploreWorks();
  };

  // 榜单分类切换
  document.querySelectorAll("#lb-cat-pills .pill").forEach((btn) => {
    btn.onclick = () => {
      state.lbCategory = btn.dataset.cat;
      document.querySelectorAll("#lb-cat-pills .pill").forEach((b) => b.classList.toggle("active", b === btn));
      loadLeaderboard();
    };
  });

  // 新建豆列
  document.getElementById("open-create-col-btn").onclick = () => {
    if (!state.currentUser) {
      openAuthModal("login");
      return;
    }
    document.getElementById("create-col-form").classList.toggle("hidden");
  };
  document.getElementById("cancel-create-col-btn").onclick = () => {
    document.getElementById("create-col-form").classList.add("hidden");
  };
  document.getElementById("create-col-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const res = await apiFetch("/api/collections", {
        method: "POST",
        body: JSON.stringify({
          title: document.getElementById("col-title-input").value,
          description: document.getElementById("col-desc-input").value || null,
        }),
      });
      document.getElementById("col-title-input").value = "";
      document.getElementById("col-desc-input").value = "";
      document.getElementById("create-col-form").classList.add("hidden");
      showToast("豆列创建成功！");
      await refreshMyCollectionsCache();
      openCollectionDetail(res.collection.id);
    } catch (err) {
      showToast(err.message, true);
    }
  };

  // 登录/注册弹窗
  document.getElementById("close-auth-modal").onclick = () => {
    document.getElementById("auth-modal").classList.add("hidden");
  };
  document.getElementById("tab-login-btn").onclick = () => openAuthModal("login");
  document.getElementById("tab-register-btn").onclick = () => openAuthModal("register");
  document.getElementById("auth-form").onsubmit = async (e) => {
    e.preventDefault();
    const username = document.getElementById("auth-username").value;
    const password = document.getElementById("auth-password").value;
    const nickname = document.getElementById("auth-nickname").value;
    try {
      const res =
        state.authMode === "login"
          ? await apiFetch("/api/auth/login", {
              method: "POST",
              body: JSON.stringify({ username, password }),
            })
          : await apiFetch("/api/auth/register", {
              method: "POST",
              body: JSON.stringify({ username, password, nickname }),
            });
      state.currentUser = res.user;
      document.getElementById("auth-modal").classList.add("hidden");
      document.getElementById("auth-password").value = "";
      renderAuthArea();
      await refreshMyCollectionsCache();
      showToast(`欢迎回来，${res.user.nickname}！`);
      // 登录会改变豆列编辑权限、本人主页和关注状态，按当前页面重新读取。
      if (state.activeTab === "work-detail" && state.currentWorkId) {
        await loadWorkDetail(state.currentWorkId);
      } else if (state.activeTab === "collections" && state.currentCollectionId) {
        await openCollectionDetail(state.currentCollectionId);
      } else if (state.activeTab === "profile" && state.currentProfileUserId) {
        await openUserProfile(state.currentProfileUserId);
      } else if (state.activeTab === "community") {
        await loadCommunityView();
      }
    } catch (err) {
      showToast(err.message, true);
    }
  };

  // 初始化读取当前会话并加载广场数据
  try {
    const me = await apiFetch("/api/auth/me");
    state.currentUser = me.user;
  } catch (_) {
    state.currentUser = null;
  }
  renderAuthArea();
  await Promise.all([loadTagsBar(), loadExploreWorks()]);
}

window.addEventListener("DOMContentLoaded", initApp);
