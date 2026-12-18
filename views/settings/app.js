import { createApi } from "./api.js";
import {
  collectFormData,
  renderSchemaFields,
} from "./form-renderer.js";
import {
  renderGroupCards,
  renderGroupDetailHeader,
} from "./group-view.js";
import { createThemeController } from "./theme.js";

const bridge = window.AstrBotPluginView;
const DEFAULT_GROUP_ID = "__default__";
const COLLAPSED_GROUP_OBJECT_PATHS = new Set(["perms"]);
const EXPANDED_GROUP_OBJECT_PATHS = new Set(["vote_ban"]);
const FOLLOW_DEFAULT_KEY = "follow_default";

let accounts = [];
let currentAccount = "";
let api = null;
let bootstrapData = null;
let currentGroup = null;
let allGroups = [];
let groupListError = null;
let detachContextHandler = null;
let themeController = null;
let groupRoleSyncToken = 0;
let accountSwitchToken = 0;
let accountSwitching = false;
let formDirty = false;

const $ = (id) => document.getElementById(id);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const els = {
  ...Object.fromEntries(
    [
      "groupForm",
      "accountSelect",
      "accountStatus",
      "groupList",
      "groupSearchInput",
      "currentGroupName",
      "currentGroupMeta",
      "groupListCount",
      "toastLayer",
      "toggleThemeBtn",
      "refreshGroupsBtn",
      "saveGroupBtn",
      "resetGroupBtn",
      "globalListPanel",
      "globalListContent",
      "globalBanWordsPanel",
      "globalListDisplay",
      "globalListSearchInput",
      "globalListBatchInput",
      "overwriteGlobalListBtn",
      "appendGlobalListBtn",
      "deleteSelectedListBtn",
      "groupActions",
      "globalBanWordsDisplay",
      "builtinBanWordsDisplay",
      "builtinBanWordsVersion",
      "globalBanWordsBatchInput",
      "appendGlobalBanWordsBtn",
      "overwriteGlobalBanWordsBtn",
      "deleteSelectedBanWordsBtn",
      "restoreBuiltinBanWordsBtn",
      "importSelectedBanWordsBtn",
      "pendingPanel",
      "pendingDisplay",
      "refreshPendingBtn",
      "clearStalePendingBtn",
      "groupListPanel",
      "groupSearchWrap",
      "globalSidePanel",
      "globalListSideActions",
      "globalBanWordsSideActions",
      "pendingSideActions",
    ].map((id) => [id, $(id)])
  ),
  viewTabs: document.querySelectorAll(".view-tab"),
  globalListTabs: document.querySelectorAll(".global-list-tab"),
};

let currentGlobalType = "allow";
let currentView = "group";
let globalListKeyword = "";
let globalListData = { allow: [], block: [] };
let globalBanWordsData = { global: [], builtin: [] };
let pendingData = [];
const globalLoading = { list: true, banWords: true, pending: true };

function setGlobalLoading(section, loading) {
  globalLoading[section] = loading;
  const panels = {
    list: [els.globalListContent, els.globalListSideActions],
    banWords: [els.globalBanWordsPanel, els.globalBanWordsSideActions],
    pending: [els.pendingPanel],
  }[section];
  panels.forEach((panel) => { panel.inert = loading; });
  if (section === "pending") {
    els.clearStalePendingBtn.disabled = loading;
  }
}

function updateThemeButton() {
  if (els.toggleThemeBtn && themeController) {
    els.toggleThemeBtn.textContent = themeController.getButtonLabel();
  }
}

function showToast(message, type = "success") {
  const node = el("div", `toast ${type}`, message);
  els.toastLayer.appendChild(node);
  setTimeout(() => {
    // 锁定当前实际高度再塌缩：否则 max-height 从 240px 起算，
    // 布局高度要到动画末尾才开始收缩，后续 toast 会先卡住再跳变，
    // 无法平滑补位到第一条的位置。
    node.style.maxHeight = `${node.offsetHeight}px`;
    void node.offsetHeight;
    node.classList.add("is-leaving");
    node.style.maxHeight = "0px";
    setTimeout(() => node.remove(), 350);
  }, 2600);
}

async function runAction(fn) {
  try {
    return await fn();
  } catch (error) {
    showToast(error.message, "error");
    return null;
  }
}

function debounce(fn, delay = 150) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), delay);
  };
}

function isGroupFieldDisabled(path) {
  return Boolean(
    currentGroup &&
    !currentGroup.is_default_group &&
    currentGroup.config?.[FOLLOW_DEFAULT_KEY] &&
    path !== FOLLOW_DEFAULT_KEY
  );
}

function updateGroupActionState() {
  const isDefaultGroup = Boolean(currentGroup?.is_default_group);
  const isAccountDefault = Boolean(currentGroup?.is_account_default_group);
  const isFollowingDefault = Boolean(currentGroup?.config?.[FOLLOW_DEFAULT_KEY]);

  // 账号默认配置可以“恢复为全局默认”；全局默认配置不支持重置
  els.resetGroupBtn.disabled = (isDefaultGroup && !isAccountDefault) || isFollowingDefault;
  els.resetGroupBtn.textContent = isAccountDefault
    ? "恢复为全局默认"
    : isDefaultGroup
      ? "全局默认配置不支持重置"
      : isFollowingDefault
        ? "当前正在跟随默认配置"
        : "恢复当前项默认值";
  els.saveGroupBtn.textContent = isAccountDefault
    ? "保存本账号默认配置"
    : isDefaultGroup
      ? "保存全局默认配置"
      : "保存当前项配置";
}

function applyGroupList(groups) {
  if (!bootstrapData) {
    return;
  }
  allGroups = Array.isArray(groups) ? groups : [];
  bootstrapData.groups = allGroups;
  filterAndRenderGroups();
}

function accountLabel(item) {
  const qq = item.bot_id || "未知账号";
  const platform = item.platform_id ? ` · ${item.platform_id}` : "";
  return `QQ ${qq}${platform}${item.online ? "" : "（离线）"}`;
}

function renderAccountSelect() {
  if (!els.accountSelect) {
    return;
  }
  els.accountSelect.innerHTML = "";
  if (!accounts.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "无可用账号";
    els.accountSelect.appendChild(option);
    els.accountSelect.disabled = true;
    if (els.accountStatus) {
      els.accountStatus.textContent = "请先在 AstrBot 中连接机器人";
    }
    return;
  }
  els.accountSelect.disabled = accountSwitching;
  for (const item of accounts) {
    const option = document.createElement("option");
    option.value = item.bot_id;
    option.textContent = accountLabel(item);
    option.selected = item.bot_id === currentAccount;
    els.accountSelect.appendChild(option);
  }
  if (els.accountStatus) {
    const active = accounts.find((item) => item.bot_id === currentAccount);
    if (!active) {
      els.accountStatus.textContent = "";
    } else if (active.online) {
      els.accountStatus.textContent = "在线，群列表与配置只属于该账号";
    } else {
      els.accountStatus.textContent = "离线，显示上次同步的群与配置";
    }
  }
}

async function switchAccount(botId) {
  const target = String(botId || "").trim();
  if (!target || target === currentAccount) {
    return;
  }
  if (accountSwitching) {
    return;
  }
  accountSwitching = true;
  els.accountSelect.disabled = true;
  const panels = document.querySelectorAll(".workspace-grid, .sidebar-foot, .view-tabs, #globalSidePanel, #groupListPanel");
  panels.forEach((panel) => { panel.inert = true; });
  if (!(await flushDirtyGroup())) {
    accountSwitching = false;
    panels.forEach((panel) => { panel.inert = false; });
    renderAccountSelect();
    return;
  }
  const previous = {
    account: currentAccount,
    group: currentGroup,
    bootstrap: bootstrapData,
    groups: allGroups,
    accounts,
    groupListError,
    globalListData,
    globalBanWordsData,
    pendingData,
    globalLoading: { ...globalLoading },
  };
  const requestToken = ++accountSwitchToken;
  currentAccount = target;
  currentGroup = null;
  globalListData = { allow: [], block: [] };
  globalBanWordsData = { global: [], builtin: [] };
  pendingData = [];
  for (const section of Object.keys(globalLoading)) {
    setGlobalLoading(section, true);
  }
  for (const container of [els.globalListDisplay, els.globalBanWordsDisplay, els.builtinBanWordsDisplay, els.pendingDisplay]) {
    container.innerHTML = "";
  }
  globalListKeyword = "";
  els.globalListSearchInput.value = "";
  els.globalListBatchInput.value = "";
  els.globalBanWordsBatchInput.value = "";
  els.builtinBanWordsVersion.textContent = "";
  try {
    if (!(await loadBootstrapData(requestToken))) {
      return;
    }
    scheduleGroupRoleSync();
    await loadGroupConfig(DEFAULT_GROUP_ID, false, requestToken);
    if (requestToken !== accountSwitchToken) {
      return;
    }
    if (currentView === "global") {
      await loadCurrentGlobalTab(requestToken);
    }
  } catch (error) {
    if (requestToken !== accountSwitchToken) {
      return;
    }
    // 作废目标账号已发出的角色刷新，避免它回包后覆盖回退的旧账号列表
    groupRoleSyncToken += 1;
    currentAccount = previous.account;
    currentGroup = previous.group;
    bootstrapData = previous.bootstrap;
    allGroups = previous.groups;
    accounts = previous.accounts;
    groupListError = previous.groupListError;
    globalListData = previous.globalListData;
    globalBanWordsData = previous.globalBanWordsData;
    pendingData = previous.pendingData;
    for (const [section, loading] of Object.entries(previous.globalLoading)) {
      setGlobalLoading(section, loading);
    }
    renderGlobalList();
    renderGlobalBanWords();
    renderPendingApprovals();
    renderAccountSelect();
    filterAndRenderGroups();
    if (previous.group) {
      renderGroupForm(previous.group);
    }
    if (currentView === "global") {
      switchView("global");
    }
    showToast(error.message, "error");
  } finally {
    accountSwitching = false;
    panels.forEach((panel) => { panel.inert = false; });
    renderAccountSelect();
  }
}

function scheduleGroupRoleSync(options = {}) {
  const requestToken = ++groupRoleSyncToken;
  syncGroupRoles(requestToken, options);
}

function filterAndRenderGroups() {
  const keyword = String(els.groupSearchInput.value || "")
    .trim()
    .toLowerCase();
  const groups = keyword
    ? allGroups.filter((group) => {
        const groupId = String(group.group_id || "").toLowerCase();
        const groupName = String(group.group_name || "").toLowerCase();
        return groupId.includes(keyword) || groupName.includes(keyword);
      })
    : allGroups;

  const chatCount = groups.filter((group) => !group.is_default_group).length;
  els.groupListCount.textContent = keyword
    ? `筛选出 ${chatCount} 个群聊`
    : `${chatCount} 个群聊`;
  renderGroupCards({
    root: els.groupList,
    groups,
    currentGroupId: currentGroup?.group_id || "",
    emptyText: groupListError && !groups.length ? groupListError : "当前没有可显示的群。",
    onSelect: async (groupId) => {
      try {
        // 全局视图下选群视为回到群配置，避免群名覆盖全局标题
        if (currentView === "global") {
          switchView("group");
        }
        await switchGroup(groupId);
      } catch (error) {
        showToast(error.message, "error");
      }
    },
  });
}

function markFormDirty() {
  formDirty = true;
}

function updateActiveGroupCard() {
  const activeId = String(currentGroup?.group_id || "");
  els.groupList.querySelectorAll(".group-card").forEach((card) => {
    card.classList.toggle("is-active", card.dataset.groupId === activeId);
  });
}

function setFieldsDisabled(disabled) {
  els.groupForm.querySelectorAll("[data-path]").forEach((node) => {
    if (node.dataset.path === FOLLOW_DEFAULT_KEY) {
      return;
    }
    node.disabled = disabled;
  });
  els.groupForm.querySelectorAll(".field, .form-object").forEach((field) => {
    field.classList.toggle("is-disabled", disabled);
  });
}

function renderGroupForm(groupPayload) {
  currentGroup = groupPayload;

  renderGroupDetailHeader(els, groupPayload);
  const rawSchema = bootstrapData.schema.group || {};
  // 默认配置本身就是被跟随的对象，不需要"跟随默认配置"开关
  const schema = groupPayload?.is_default_group
    ? Object.fromEntries(
        Object.entries(rawSchema).filter(([key]) => key !== FOLLOW_DEFAULT_KEY)
      )
    : rawSchema;
  renderSchemaFields(
    els.groupForm,
    schema,
    groupPayload?.config || {},
    {
      collapsedObjectPaths: COLLAPSED_GROUP_OBJECT_PATHS,
      expandedObjectPaths: EXPANDED_GROUP_OBJECT_PATHS,
      isFieldDisabled: isGroupFieldDisabled,
      // 跟随开关置顶；投票禁言/权限管理等无分组项沉底
      leadingPaths: [FOLLOW_DEFAULT_KEY],
      // 面板分组定义表（组名/组说明/成员/排序），来自 schema
      groups: bootstrapData.schema.groups || {},
    }
  );
  bindFollowDefaultToggle();
  updateGroupActionState();
  updateActiveGroupCard();
}

async function loadBootstrapData(requestToken = accountSwitchToken) {
  const data = await api.safeGet("settings/bootstrap");
  if (requestToken !== accountSwitchToken) {
    return false;
  }
  bootstrapData = data;
  accounts = Array.isArray(data.accounts) ? data.accounts : [];
  currentAccount = data.account || "";
  renderAccountSelect();
  groupListError = data.refresh_error || null;
  applyGroupList(data.groups || []);
  if (groupListError) {
    showToast(groupListError, "error");
  }
  return true;
}

async function syncGroupRoles(requestToken, options = {}) {
  const { force = false, prune = true } = options;
  try {
    const groups = await api.safePost("settings/groups/roles", {
      force: force ? "1" : "0",
      prune: prune ? "1" : "0",
    });
    if (requestToken !== groupRoleSyncToken) {
      return;
    }
    applyGroupList(groups || []);
  } catch (error) {
    if (requestToken === groupRoleSyncToken) {
      console.debug?.("Failed to sync group bot roles", error);
    }
  }
}

async function refreshGroupsListOnly() {
  const result = await api.safePost("settings/groups/refresh", { details: "0" });
  groupListError = result.refresh_error || null;
  applyGroupList(result.groups || []);
  if (groupListError) {
    showToast(groupListError, "error");
  }
  return groupListError;
}

async function calibrateGroups() {
  const result = await api.safePost("settings/groups/calibrate", {});
  applyGroupList(result.groups || []);
  const failed = Array.isArray(result.failed) ? result.failed : [];
  if (failed.length) {
    const names = failed
      .map((item) => item.group_name || item.group_id)
      .join("、")
      .slice(0, 120);
    showToast(`人数校准失败（${failed.length} 个群）：${names}`, "error");
  } else {
    showToast("人数已校准");
  }
  return failed;
}

async function loadGroupConfig(groupId, force = false, requestToken = accountSwitchToken) {
  const target = String(groupId || currentGroup?.group_id || DEFAULT_GROUP_ID).trim();
  if (!target) {
    showToast("先从左侧选择一个群", "error");
    return;
  }

  const data = await api.safeGet("settings/group", {
    group_id: target,
    force: force ? "1" : "0",
  });
  if (requestToken !== accountSwitchToken) {
    return;
  }
  renderGroupForm(data);
  formDirty = false;
}

function bindFollowDefaultToggle() {
  const followDefaultInput = els.groupForm.querySelector(
    `[data-path="${FOLLOW_DEFAULT_KEY}"]`
  );
  if (!followDefaultInput) {
    return;
  }

  followDefaultInput.addEventListener("change", () => {
    if (!currentGroup?.config) {
      return;
    }
    const following = Boolean(followDefaultInput.checked);
    currentGroup.config[FOLLOW_DEFAULT_KEY] = following;
    // 轻量切换：仅翻转禁用态，不重建整个表单
    setFieldsDisabled(following);
    updateGroupActionState();
    updateActiveGroupCard();
  });
}

async function persistGroupConfig(groupId, options = {}) {
  const {
    refreshList = true,
    rerenderCurrent = true,
    successMessage = "",
  } = options;
  const target = String(groupId || currentGroup?.group_id || "").trim();
  if (!target) {
    showToast("先加载群配置再保存", "error");
    return null;
  }
  const data = await api.safePost("settings/group", {
    group_id: target,
    config: collectFormData(els.groupForm),
  });
  if (rerenderCurrent) {
    renderGroupForm(data);
  } else {
    currentGroup = data;
  }
  formDirty = false;
  if (refreshList) {
    await refreshGroupsListOnly();
  }
  if (successMessage) {
    showToast(successMessage);
  }
  return data;
}

async function flushDirtyGroup() {
  if (!formDirty || !currentGroup) {
    return true;
  }
  if (!els.groupForm.querySelector("[data-path]")) {
    return true;
  }
  try {
    await persistGroupConfig(currentGroup.group_id, {
      refreshList: false,
      rerenderCurrent: false,
    });
    return true;
  } catch (error) {
    showToast(error.message, "error");
    return false;
  }
}

async function switchGroup(groupId) {
  const target = String(groupId || "").trim();
  if (!target) {
    return;
  }
  const currentGroupId = String(currentGroup?.group_id || "").trim();
  if (currentGroupId !== target && !(await flushDirtyGroup())) {
    return;
  }
  await loadGroupConfig(target);
}

async function saveGroupConfig() {
  const target = String(currentGroup?.group_id || "").trim();
  const successMessage = currentGroup?.is_account_default_group
    ? "本账号默认配置已保存"
    : currentGroup?.is_default_group
      ? "全局默认配置已保存"
      : `群 ${target} 配置已保存`;
  const data = await persistGroupConfig(target, { successMessage });
  return data;
}

async function resetGroupConfig() {
  const target = String(currentGroup?.group_id || "").trim();
  if (!target) {
    showToast("先加载群配置再重置", "error");
    return;
  }
  const data = await api.safePost("settings/group/reset", { group_id: target });
  renderGroupForm(data);
  formDirty = false;
  await refreshGroupsListOnly();
  showToast(
    currentGroup?.is_account_default_group
      ? "本账号默认配置已恢复为全局默认"
      : `群 ${target} 已恢复默认配置`
  );
}

function switchView(view) {
  const isGlobal = view === "global";
  currentView = view;

  els.globalListPanel.classList.toggle("is-hidden", !isGlobal);
  // 侧边栏按视图切换：群视图显示搜索+群导航，全局视图显示全局控制面板
  els.groupSearchWrap?.classList.toggle("is-hidden", isGlobal);
  els.groupListPanel.classList.toggle("is-hidden", isGlobal);
  els.globalSidePanel?.classList.toggle("is-hidden", !isGlobal);
  updateGlobalSideActions();
  els.groupForm.style.display = isGlobal ? "none" : "";
  els.groupActions.style.display = isGlobal ? "none" : "";
  els.currentGroupName.textContent = isGlobal
    ? "全局配置"
    : currentGroup?.group_info?.group_name || "未选择群";
  if (els.currentGroupMeta) {
    if (!isGlobal && currentGroup) {
      renderGroupDetailHeader(els, currentGroup);
    } else {
      els.currentGroupMeta.textContent = "";
    }
  }

  els.viewTabs.forEach((tab) => {
    const active = tab.dataset.view === view;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", String(active));
  });

  if (isGlobal) {
    switchGlobalTab(currentGlobalType);
  }
}

function updateGlobalSideActions() {
  // 仅全局视图显示侧边栏操作按钮：黑白名单/禁词/待审核各页签显示各自按钮
  const isListTab = currentGlobalType === "allow" || currentGlobalType === "block";
  const isBanWordsTab = currentGlobalType === "ban-words";
  const isPendingTab = currentGlobalType === "pending";
  els.globalListSideActions?.classList.toggle("is-hidden", currentView !== "global" || !isListTab);
  els.globalBanWordsSideActions?.classList.toggle("is-hidden", currentView !== "global" || !isBanWordsTab);
  els.pendingSideActions?.classList.toggle("is-hidden", currentView !== "global" || !isPendingTab);
}

async function loadGlobalSection(section, endpoint, onData, requestToken = accountSwitchToken) {
  setGlobalLoading(section, true);
  try {
    const data = await api.safeGet(endpoint);
    if (requestToken !== accountSwitchToken) {
      return null;
    }
    onData(data);
    setGlobalLoading(section, false);
    return data;
  } catch (error) {
    if (accountSwitching && requestToken === accountSwitchToken) throw error;
    showToast(error.message, "error");
    return null;
  }
}

function loadCurrentGlobalTab(requestToken = accountSwitchToken) {
  if (currentGlobalType === "pending") {
    return loadPendingApprovals(requestToken);
  }
  if (currentGlobalType === "ban-words") {
    return loadGlobalBanWords(requestToken);
  }
  return loadGlobalLists(requestToken);
}

function switchGlobalTab(type) {
  const isBanWords = type === "ban-words";
  const isPending = type === "pending";
  currentGlobalType = type;
  const titles = { allow: "全局白名单", block: "全局黑名单", "ban-words": "全局禁词", pending: "待审核队列" };
  els.currentGroupName.textContent = titles[type] || "全局配置";
  if (els.currentGroupMeta) {
    els.currentGroupMeta.textContent = "";
  }
  els.globalListContent.classList.toggle("is-hidden", isBanWords || isPending);
  els.globalBanWordsPanel.classList.toggle("is-hidden", !isBanWords);
  els.pendingPanel.classList.toggle("is-hidden", !isPending);
  updateGlobalSideActions();
  // 切换页签时清空名单搜索
  globalListKeyword = "";
  if (els.globalListSearchInput) {
    els.globalListSearchInput.value = "";
  }
  loadCurrentGlobalTab();
}

function formatPendingTime(ts) {
  const millis = Number(ts) * 1000;
  if (!Number.isFinite(millis) || millis <= 0) {
    return "未知时间";
  }
  return new Date(millis).toLocaleString();
}

function loadPendingApprovals(requestToken = accountSwitchToken) {
  return loadGlobalSection(
    "pending",
    "settings/pending",
    (data) => {
      pendingData = data;
      renderPendingApprovals();
    },
    requestToken
  );
}

function pendingActionButton(action, key, text, className) {
  const btn = el("button", className, text);
  btn.type = "button";
  btn.dataset.pendingKey = key;
  btn.dataset.pendingAction = action;
  return btn;
}

function renderPendingApprovals() {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const container = els.pendingDisplay;
  container.innerHTML = "";

  const body = el("div", "global-list-scroll");
  container.append(el("div", "global-list-count", `共 ${pendingData.length} 条`), body);

  if (!pendingData.length) {
    body.appendChild(el("div", "global-list-empty", "当前没有待审核的进群申请。"));
    return;
  }

  const list = el("div", "pending-cards");
  pendingData.forEach((item) => {
    const card = el("div", "card pending-card");

    const head = el("div", "pending-card-head");
    head.appendChild(el("span", "pending-card-group", item.group_name || item.gid));
    if (!item.fresh) {
      head.appendChild(el("span", "soft-badge stale", "已过期"));
    }
    head.appendChild(el("span", "pending-card-time", formatPendingTime(item.ts)));

    const user = el("div", "pending-card-user", item.nickname || "未知昵称");
    user.appendChild(el("span", "qq", item.uid));

    const actions = el("div", "pending-card-actions");
    actions.append(
      pendingActionButton("approve", item.key, "批准", "primary-button"),
      pendingActionButton("reject", item.key, "驳回", "ghost-button"),
      pendingActionButton("drop", item.key, "清除", "global-list-row-del"),
    );

    card.append(head, user);
    const comment = (item.comment || "").trim();
    if (comment) {
      card.appendChild(el("div", "pending-card-comment", comment));
    }
    card.appendChild(actions);
    list.appendChild(card);
  });
  body.appendChild(list);
  // 事件委托：整表共用一个监听器，避免逐行绑定
  list.addEventListener("click", (e) => {
    const btn = e.target instanceof Element ? e.target.closest("[data-pending-action]") : null;
    if (!btn || btn.disabled || account !== currentAccount || requestToken !== accountSwitchToken || globalLoading.pending) {
      return;
    }
    const { pendingKey, pendingAction } = btn.dataset;
    if (pendingAction === "approve") {
      settlePendingApproval(pendingKey, true, btn);
    } else if (pendingAction === "reject") {
      settlePendingApproval(pendingKey, false, btn);
    } else if (pendingAction === "drop") {
      dropPending("settings/pending/drop", { key: pendingKey }, (n) => `已清除 ${n} 条`);
    }
  });
}

async function settlePendingApproval(key, approve, btn) {
  if (accountSwitching || globalLoading.pending) return;
  const action = approve ? "批准" : "驳回";
  try {
    if (btn) btn.disabled = true;
    const result = await api.safePost(`settings/pending/${approve ? "approve" : "reject"}`, { key });
    showToast(result.message || `已${action}`);
    await loadPendingApprovals();
  } catch (error) {
    showToast(error.message, "error");
    if (btn) btn.disabled = false;
  }
}

async function dropPending(endpoint, body, formatMessage) {
  if (accountSwitching || globalLoading.pending) return;
  await runAction(async () => {
    const result = await api.safePost(endpoint, body);
    showToast(formatMessage(result.cleared ?? 0));
    await loadPendingApprovals();
  });
}

function loadGlobalBanWords(requestToken = accountSwitchToken) {
  return loadGlobalSection(
    "banWords",
    "settings/global-ban-words",
    (data) => {
      globalBanWordsData = data;
      renderGlobalBanWords();
    },
    requestToken
  );
}

function renderItemList({ container, items, emptyText, checkClass = "", actionLabel, onAction, countText = "" }) {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const listType = currentGlobalType;
  container.innerHTML = "";

  const body = el("div", "global-list-scroll");
  container.append(el("div", "global-list-count", countText || `共 ${items.length} 个`), body);

  if (!items.length) {
    body.appendChild(el("div", "global-list-empty", emptyText));
    return;
  }

  if (checkClass) {
    const selectAll = el("label", "ban-word-select-all");
    const selectAllInput = document.createElement("input");
    selectAllInput.type = "checkbox";
    selectAllInput.addEventListener("change", () => {
      container.querySelectorAll(`.${checkClass}`).forEach((input) => {
        input.checked = selectAllInput.checked;
      });
    });
    selectAll.append(selectAllInput, document.createTextNode("全选"));
    body.appendChild(selectAll);
  }

  const list = el("div", "global-list-rows");
  items.forEach((item, index) => {
    const row = el("div", "global-list-row");
    let label;
    if (checkClass) {
      label = el("label", "ban-word-row-label");
      const input = el("input", checkClass);
      input.type = "checkbox";
      input.value = item;
      label.append(input, document.createTextNode(item));
    } else {
      label = el("span", "global-list-row-label", item);
    }
    const action = el("button", "global-list-row-del", actionLabel);
    action.type = "button";
    action.dataset.actionIndex = String(index);
    row.append(label, action);
    list.appendChild(row);
  });
  body.appendChild(list);
  // 事件委托：整表共用一个监听器，避免逐行绑定
  list.addEventListener("click", (e) => {
    const btn = e.target instanceof Element ? e.target.closest("[data-action-index]") : null;
    if (!btn || btn.disabled || account !== currentAccount || requestToken !== accountSwitchToken || listType !== currentGlobalType) {
      return;
    }
    const index = Number(btn.dataset.actionIndex);
    onAction(items[index], index, items);
  });
}

function renderGlobalBanWords() {
  els.builtinBanWordsVersion.textContent = `当前版本：${globalBanWordsData.builtin_version || "未知"}`;
  renderItemList({
    container: els.globalBanWordsDisplay,
    items: globalBanWordsData.global || [],
    emptyText: "当前全局禁词为空。",
    checkClass: "global-ban-word-check",
    actionLabel: "删除",
    onAction: (word) => removeGlobalBanWord(word),
  });
  renderItemList({
    container: els.builtinBanWordsDisplay,
    items: globalBanWordsData.builtin || [],
    emptyText: "所有内置禁词均已导入。",
    checkClass: "builtin-ban-word-check",
    actionLabel: "导入",
    onAction: (word) => importBuiltinBanWords([word], "内置禁词已导入"),
  });
}

function getBatchItems(input) {
  return [...new Set(
    input.value
      .split(/\n+/)
      .map((item) => item.trim())
      .filter(Boolean)
  )];
}

async function mutateGlobalBanWords(endpoint, body, message, { clearInput = false } = {}) {
  if (accountSwitching || globalLoading.banWords) return;
  await runAction(async () => {
    globalBanWordsData.global = await api.safePost(endpoint, body);
    if (clearInput) els.globalBanWordsBatchInput.value = "";
    await loadGlobalBanWords();
    showToast(message);
  });
}

function saveGlobalBanWords(words, message) {
  return mutateGlobalBanWords("settings/global-ban-words", { words }, message, { clearInput: true });
}

function importBuiltinBanWords(words, message) {
  return mutateGlobalBanWords("settings/global-ban-words/import", { words }, message);
}

async function removeGlobalBanWord(word) {
  if (!(await showConfirm(`确定删除禁词“${word}”吗？`))) return;
  await saveGlobalBanWords(
    globalBanWordsData.global.filter((item) => item !== word),
    "全局禁词已删除"
  );
}

function getCheckedValues(container, checkClass, emptyMessage) {
  const values = [...container.querySelectorAll(`.${checkClass}:checked`)]
    .map((input) => input.value);
  if (!values.length) {
    showToast(emptyMessage, "error");
    return null;
  }
  return values;
}

async function removeSelectedGlobalBanWords() {
  const words = getCheckedValues(els.globalBanWordsDisplay, "global-ban-word-check", "请先选择全局禁词");
  if (!words || !(await showConfirm(`确定删除选中的 ${words.length} 个禁词吗？`))) return;
  const removed = new Set(words);
  await saveGlobalBanWords(
    globalBanWordsData.global.filter((word) => !removed.has(word)),
    `已删除 ${words.length} 个全局禁词`
  );
}

async function importSelectedBanWords() {
  if (accountSwitching || globalLoading.banWords) return;
  const words = getCheckedValues(els.builtinBanWordsDisplay, "builtin-ban-word-check", "请先选择内置禁词");
  if (!words) return;
  await importBuiltinBanWords(words, `已导入 ${words.length} 个内置禁词`);
}

async function appendGlobalBanWords() {
  const words = getBatchItems(els.globalBanWordsBatchInput);
  if (!words.length) {
    showToast("输入框为空", "error");
    return;
  }
  await saveGlobalBanWords([...globalBanWordsData.global, ...words], "全局禁词已添加");
}

async function overwriteGlobalBanWords() {
  if (!(await showConfirm("确定覆写全局禁词吗？"))) return;
  await saveGlobalBanWords(getBatchItems(els.globalBanWordsBatchInput), "全局禁词已覆写");
}

async function restoreBuiltinBanWords() {
  if (accountSwitching || globalLoading.banWords) return;
  if (!(await showConfirm("确定以当前内置禁词覆盖全局禁词吗？"))) return;
  await mutateGlobalBanWords("settings/global-ban-words/restore", {}, "已恢复内置禁词");
}

function loadGlobalLists(requestToken = accountSwitchToken) {
  return loadGlobalSection(
    "list",
    "settings/global-list",
    (data) => {
      globalListData = data;
      renderGlobalList();
    },
    requestToken
  );
}

async function saveGlobalList(listType, items, message, { clearInput = false } = {}) {
  await runAction(async () => {
    const saved = await api.safePost("settings/global-list", { type: listType, items });
    globalListData[listType] = Array.isArray(saved) ? saved : items;
    if (currentGlobalType === listType) {
      if (clearInput) els.globalListBatchInput.value = "";
      renderGlobalList();
    }
    showToast(message);
  });
}

function renderGlobalList() {
  const listType = currentGlobalType;
  const all = globalListData[listType] || [];
  const keyword = globalListKeyword.trim();
  const shown = all
    .map((uid, index) => ({ uid, index }))
    .filter((entry) => !keyword || String(entry.uid).includes(keyword));
  renderItemList({
    container: els.globalListDisplay,
    items: shown.map((entry) => entry.uid),
    emptyText: keyword ? "没有匹配的QQ号。" : "当前名单为空。",
    countText: keyword ? `共 ${all.length} 个 · 筛选出 ${shown.length} 个` : "",
    checkClass: "global-list-check",
    actionLabel: "删除",
    onAction: async (uid, shownIndex) => {
      if (accountSwitching || globalLoading.list) return;
      if (!(await showConfirm(`确定删除 ${uid} 吗？`))) return;
      await saveGlobalList(
        listType,
        all.filter((_, i) => i !== shown[shownIndex].index),
        "已删除"
      );
    },
  });
}

async function removeSelectedGlobalList() {
  if (accountSwitching || globalLoading.list) return;
  const listType = currentGlobalType;
  const values = getCheckedValues(els.globalListDisplay, "global-list-check", "请先选择要删除的QQ号");
  if (!values || !(await showConfirm(`确定删除选中的 ${values.length} 个QQ号吗？`))) return;
  const del = new Set(values);
  await saveGlobalList(
    listType,
    (globalListData[listType] || []).filter((uid) => !del.has(uid)),
    `已删除 ${values.length} 个`
  );
}

function showConfirm(message) {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const listType = currentGlobalType;
  return new Promise((resolve) => {
    const overlay = el("div", "confirm-overlay");
    const close = (result) => {
      overlay.remove();
      resolve(result);
    };
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) close(false);
    });

    const cancelBtn = el("button", "ghost-button", "取消");
    cancelBtn.addEventListener("click", () => close(false));

    const confirmBtn = el("button", "primary-button", "确定");
    confirmBtn.addEventListener("click", () =>
      close(account === currentAccount && requestToken === accountSwitchToken && listType === currentGlobalType)
    );

    const actions = el("div", "confirm-actions");
    actions.append(cancelBtn, confirmBtn);
    const box = el("div", "confirm-box");
    box.append(el("p", "confirm-message", message), actions);
    overlay.appendChild(box);
    document.body.appendChild(overlay);
  });
}

async function overwriteGlobalList() {
  if (accountSwitching || globalLoading.list) return;
  const listType = currentGlobalType;
  const label = listType === "allow" ? "白名单" : "黑名单";
  const items = getBatchItems(els.globalListBatchInput);
  if (!(await showConfirm(`确定覆写全局${label}吗？`))) return;
  await saveGlobalList(listType, items, `全局${label}已覆写`, { clearInput: true });
}

async function appendGlobalList() {
  if (accountSwitching || globalLoading.list) return;
  const listType = currentGlobalType;
  const batchItems = getBatchItems(els.globalListBatchInput);
  if (!batchItems.length) {
    showToast("输入框为空", "error");
    return;
  }
  const existingItems = globalListData[listType] || [];
  const existingSet = new Set(existingItems);
  const newItems = batchItems.filter((item) => !existingSet.has(item));
  if (!newItems.length) {
    showToast("所有数据均已存在，无需添加", "error");
    return;
  }
  const skipped = batchItems.length - newItems.length;
  const msg = skipped > 0
    ? `已添加 ${newItems.length} 个（${skipped} 个重复已跳过）`
    : `已添加 ${newItems.length} 个`;
  await saveGlobalList(listType, [...existingItems, ...newItems], msg, { clearInput: true });
}

function bindEvents() {
  els.accountSelect?.addEventListener("change", () => {
    switchAccount(els.accountSelect.value);
  });

  els.toggleThemeBtn.addEventListener("click", () => {
    themeController?.cyclePreference();
  });

  els.refreshGroupsBtn.addEventListener("click", async () => {
    if (els.refreshGroupsBtn.disabled) {
      return;
    }
    els.refreshGroupsBtn.disabled = true;
    const done = () => {
      els.refreshGroupsBtn.disabled = false;
    };
    try {
      const refreshError = await refreshGroupsListOnly();
      scheduleGroupRoleSync({ force: true, prune: false });
      // 全局视图下不重载群配置，避免群名覆盖全局标题
      if (currentView === "group" && currentGroup?.group_id) {
        await loadGroupConfig(currentGroup.group_id);
      }
      if (refreshError || !allGroups.some((group) => !group.is_default_group)) {
        done();
        return;
      }
      showToast("群列表已同步，人数校准中…");
      calibrateGroups()
        .catch((error) => showToast(error.message, "error"))
        .finally(done);
    } catch (error) {
      done();
      showToast(error.message, "error");
    }
  });

  els.saveGroupBtn.addEventListener("click", () => runAction(saveGroupConfig));

  els.resetGroupBtn.addEventListener("click", () =>
    runAction(async () => {
      const isAccountDefault = Boolean(currentGroup?.is_account_default_group);
      if (currentGroup?.is_default_group && !isAccountDefault) {
        showToast("全局默认配置不支持重置", "error");
        return;
      }
      if (!isAccountDefault && currentGroup?.config?.[FOLLOW_DEFAULT_KEY]) {
        showToast("当前群正在跟随默认配置，无需重置", "error");
        return;
      }
      await resetGroupConfig();
    })
  );

  els.groupSearchInput.addEventListener("input", debounce(filterAndRenderGroups));
  els.globalListSearchInput?.addEventListener(
    "input",
    debounce(() => {
      globalListKeyword = els.globalListSearchInput.value;
      renderGlobalList();
    })
  );

  els.groupForm.addEventListener("input", markFormDirty);
  els.groupForm.addEventListener("change", markFormDirty);

  els.viewTabs.forEach((tab) => {
    tab.addEventListener("click", () => switchView(tab.dataset.view));
  });

  els.globalListTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      els.globalListTabs.forEach((t) => {
        const active = t === tab;
        t.classList.toggle("is-active", active);
        t.setAttribute("aria-selected", String(active));
      });
      switchGlobalTab(tab.dataset.globalType);
    });
  });

  els.overwriteGlobalListBtn.addEventListener("click", overwriteGlobalList);
  els.appendGlobalListBtn.addEventListener("click", appendGlobalList);
  els.deleteSelectedListBtn.addEventListener("click", removeSelectedGlobalList);
  els.appendGlobalBanWordsBtn.addEventListener("click", appendGlobalBanWords);
  els.overwriteGlobalBanWordsBtn.addEventListener("click", overwriteGlobalBanWords);
  els.deleteSelectedBanWordsBtn.addEventListener("click", removeSelectedGlobalBanWords);
  els.restoreBuiltinBanWordsBtn.addEventListener("click", restoreBuiltinBanWords);
  els.importSelectedBanWordsBtn.addEventListener("click", importSelectedBanWords);
  els.refreshPendingBtn.addEventListener("click", async () => {
    const data = await loadPendingApprovals();
    if (data) {
      showToast(`待审核队列已刷新（共 ${data.length} 条）`);
    }
  });
  els.clearStalePendingBtn.addEventListener("click", () =>
    dropPending("settings/pending/drop-stale", {}, (n) => `已清除 ${n} 条过期`)
  );
}

async function init() {
  themeController = createThemeController({
    getContext: () => bridge?.getContext?.(),
    onModeChange: updateThemeButton,
  });
  themeController.bind();
  updateThemeButton();
  // SDK 可能已内联注入初始 context（含 isDark）：有就直接用，别拿空值覆盖 SDK 写好的主题。
  themeController.sync(bridge?.getContext?.() ?? null);

  if (!bridge) {
    return;
  }

  try {
    api = createApi(bridge, () => currentAccount, () => accountSwitchToken);
  } catch (error) {
    return;
  }

  try {
    if (typeof bridge.ready === "function") {
      const context = await Promise.race([
        bridge.ready(),
        new Promise((_, reject) =>
          setTimeout(() => reject(new Error("Bridge ready timeout")), 5000)
        ),
      ]);
      themeController.sync(context);
    }

    if (typeof bridge.onContext === "function") {
      detachContextHandler = bridge.onContext((context) => {
        themeController.sync(context);
      });
    } else {
      themeController.sync(bridge.getContext?.());
    }

    bindEvents();
    await loadBootstrapData();
    scheduleGroupRoleSync();
    await loadGroupConfig(DEFAULT_GROUP_ID);
  } catch (error) {
    const message = error?.message || "页面初始化失败";
    showToast(message, "error");
  }
}

window.addEventListener("beforeunload", () => {
  detachContextHandler?.();
  themeController?.detach?.();
});

init();
