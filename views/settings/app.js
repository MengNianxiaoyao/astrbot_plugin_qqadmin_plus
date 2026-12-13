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

const els = {
  groupForm: document.getElementById("groupForm"),
  accountSelect: document.getElementById("accountSelect"),
  accountStatus: document.getElementById("accountStatus"),
  groupList: document.getElementById("groupList"),
  groupSearchInput: document.getElementById("groupSearchInput"),
  currentGroupName: document.getElementById("currentGroupName"),
  currentGroupMeta: document.getElementById("currentGroupMeta"),
  groupListCount: document.getElementById("groupListCount"),
  toastLayer: document.getElementById("toastLayer"),
  toggleThemeBtn: document.getElementById("toggleThemeBtn"),
  refreshGroupsBtn: document.getElementById("refreshGroupsBtn"),
  saveGroupBtn: document.getElementById("saveGroupBtn"),
  resetGroupBtn: document.getElementById("resetGroupBtn"),
  globalListPanel: document.getElementById("globalListPanel"),
  globalListContent: document.getElementById("globalListContent"),
  globalBanWordsPanel: document.getElementById("globalBanWordsPanel"),
  globalListDisplay: document.getElementById("globalListDisplay"),
  globalListSearchInput: document.getElementById("globalListSearchInput"),
  globalListBatchInput: document.getElementById("globalListBatchInput"),
  overwriteGlobalListBtn: document.getElementById("overwriteGlobalListBtn"),
  appendGlobalListBtn: document.getElementById("appendGlobalListBtn"),
  deleteSelectedListBtn: document.getElementById("deleteSelectedListBtn"),
  groupActions: document.getElementById("groupActions"),
  globalBanWordsDisplay: document.getElementById("globalBanWordsDisplay"),
  builtinBanWordsDisplay: document.getElementById("builtinBanWordsDisplay"),
  builtinBanWordsVersion: document.getElementById("builtinBanWordsVersion"),
  globalBanWordsBatchInput: document.getElementById("globalBanWordsBatchInput"),
  appendGlobalBanWordsBtn: document.getElementById("appendGlobalBanWordsBtn"),
  overwriteGlobalBanWordsBtn: document.getElementById("overwriteGlobalBanWordsBtn"),
  deleteSelectedBanWordsBtn: document.getElementById("deleteSelectedBanWordsBtn"),
  restoreBuiltinBanWordsBtn: document.getElementById("restoreBuiltinBanWordsBtn"),
  importSelectedBanWordsBtn: document.getElementById("importSelectedBanWordsBtn"),
  pendingPanel: document.getElementById("pendingPanel"),
  pendingDisplay: document.getElementById("pendingDisplay"),
  refreshPendingBtn: document.getElementById("refreshPendingBtn"),
  clearStalePendingBtn: document.getElementById("clearStalePendingBtn"),
  groupListPanel: document.getElementById("groupListPanel"),
  groupSearchWrap: document.getElementById("groupSearchWrap"),
  globalSidePanel: document.getElementById("globalSidePanel"),
  globalListSideActions: document.getElementById("globalListSideActions"),
  globalBanWordsSideActions: document.getElementById("globalBanWordsSideActions"),
  pendingSideActions: document.getElementById("pendingSideActions"),
  workspaceGrid: document.querySelector(".workspace-grid"),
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
  const node = document.createElement("div");
  node.className = `toast ${type}`;
  node.textContent = message;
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

function buildGroupFormValues(groupPayload) {
  // 跟随默认时后端返回的已是该账号的有效默认配置；默认配置本身就是当前值
  return groupPayload?.config || {};
}

function isGroupFieldDisabled(path) {
  if (!currentGroup || currentGroup.is_default_group) {
    return false;
  }
  if (!currentGroup.config?.[FOLLOW_DEFAULT_KEY]) {
    return false;
  }
  return path !== FOLLOW_DEFAULT_KEY;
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
  clearBatchInput(els.globalListBatchInput);
  clearBatchInput(els.globalBanWordsBatchInput);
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
      if (currentGlobalType === "pending") {
        await loadPendingApprovals(requestToken);
      } else if (currentGlobalType === "ban-words") {
        await loadGlobalBanWords(requestToken);
      } else {
        await loadGlobalLists(requestToken);
      }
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
    buildGroupFormValues(groupPayload),
    {
      singleColumn: true,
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

function getCurrentGroupFormPayload() {
  return collectFormData(els.groupForm);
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
  const payload = getCurrentGroupFormPayload();
  const data = await api.safePost("settings/group", {
    group_id: target,
    config: payload,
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

  els.workspaceGrid.classList.toggle("global-list-mode", isGlobal);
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
  if (isPending) {
    loadPendingApprovals();
  } else if (isBanWords) {
    loadGlobalBanWords();
  } else {
    loadGlobalLists();
  }
}

function formatPendingTime(ts) {
  const millis = Number(ts) * 1000;
  if (!Number.isFinite(millis) || millis <= 0) {
    return "未知时间";
  }
  return new Date(millis).toLocaleString();
}

async function loadPendingApprovals(requestToken = accountSwitchToken) {
  setGlobalLoading("pending", true);
  try {
    const data = await api.safeGet("settings/pending");
    if (requestToken !== accountSwitchToken) {
      return null;
    }
    pendingData = data;
    renderPendingApprovals();
    setGlobalLoading("pending", false);
    return pendingData;
  } catch (error) {
    if (accountSwitching && requestToken === accountSwitchToken) throw error;
    showToast(error.message, "error");
    return null;
  }
}

function pendingActionButton(action, key, text, className) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = className;
  btn.textContent = text;
  btn.dataset.pendingKey = key;
  btn.dataset.pendingAction = action;
  return btn;
}

function renderPendingApprovals() {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const container = els.pendingDisplay;
  container.innerHTML = "";

  const count = document.createElement("div");
  count.className = "global-list-count";
  count.textContent = `共 ${pendingData.length} 条`;
  container.appendChild(count);

  const body = document.createElement("div");
  body.className = "global-list-scroll";
  container.appendChild(body);

  if (!pendingData.length) {
    const empty = document.createElement("div");
    empty.className = "global-list-empty";
    empty.textContent = "当前没有待审核的进群申请。";
    body.appendChild(empty);
    return;
  }

  const list = document.createElement("div");
  list.className = "pending-cards";
  pendingData.forEach((item) => {
    const card = document.createElement("div");
    card.className = "card pending-card";

    const head = document.createElement("div");
    head.className = "pending-card-head";
    const group = document.createElement("span");
    group.className = "pending-card-group";
    group.textContent = item.group_name || item.gid;
    head.appendChild(group);
    if (!item.fresh) {
      const badge = document.createElement("span");
      badge.className = "soft-badge stale";
      badge.textContent = "已过期";
      head.appendChild(badge);
    }
    const time = document.createElement("span");
    time.className = "pending-card-time";
    time.textContent = formatPendingTime(item.ts);
    head.appendChild(time);

    const user = document.createElement("div");
    user.className = "pending-card-user";
    user.textContent = item.nickname || "未知昵称";
    const qq = document.createElement("span");
    qq.className = "qq";
    qq.textContent = item.uid;
    user.appendChild(qq);

    const actions = document.createElement("div");
    actions.className = "pending-card-actions";
    actions.append(
      pendingActionButton("approve", item.key, "批准", "primary-button"),
      pendingActionButton("reject", item.key, "驳回", "ghost-button"),
      pendingActionButton("drop", item.key, "清除", "global-list-row-del"),
    );

    card.appendChild(head);
    card.appendChild(user);
    const comment = (item.comment || "").trim();
    if (comment) {
      const commentBox = document.createElement("div");
      commentBox.className = "pending-card-comment";
      commentBox.textContent = comment;
      card.appendChild(commentBox);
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
      dropPendingEntry(pendingKey);
    }
  });
}

async function settlePendingApproval(key, approve, btn) {
  if (accountSwitching || globalLoading.pending) return;
  const action = approve ? "批准" : "驳回";
  try {
    if (btn) {
      btn.disabled = true;
    }
    const result = await api.safePost(`settings/pending/${approve ? "approve" : "reject"}`, { key });
    showToast(result.message || `已${action}`);
    await loadPendingApprovals();
  } catch (error) {
    showToast(error.message, "error");
    if (btn) {
      btn.disabled = false;
    }
  }
}

async function dropPendingEntry(key) {
  if (accountSwitching || globalLoading.pending) return;
  try {
    const result = await api.safePost("settings/pending/drop", { key });
    showToast(`已清除 ${result.cleared ?? 0} 条`);
    await loadPendingApprovals();
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function clearStalePending() {
  if (accountSwitching || globalLoading.pending) return;
  try {
    const result = await api.safePost("settings/pending/drop-stale", {});
    showToast(`已清除 ${result.cleared ?? 0} 条过期`);
    await loadPendingApprovals();
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function loadGlobalBanWords(requestToken = accountSwitchToken) {
  setGlobalLoading("banWords", true);
  try {
    const data = await api.safeGet("settings/global-ban-words");
    if (requestToken !== accountSwitchToken) {
      return;
    }
    globalBanWordsData = data;
    renderGlobalBanWords();
    setGlobalLoading("banWords", false);
  } catch (error) {
    if (accountSwitching && requestToken === accountSwitchToken) throw error;
    showToast(error.message, "error");
  }
}

function renderItemList({ container, items, emptyText, checkClass = "", actionLabel, onAction, countText = "" }) {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const listType = currentGlobalType;
  container.innerHTML = "";

  const count = document.createElement("div");
  count.className = "global-list-count";
  count.textContent = countText || `共 ${items.length} 个`;
  container.appendChild(count);

  const body = document.createElement("div");
  body.className = "global-list-scroll";
  container.appendChild(body);

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "global-list-empty";
    empty.textContent = emptyText;
    body.appendChild(empty);
    return;
  }

  if (checkClass) {
    const selectAll = document.createElement("label");
    selectAll.className = "ban-word-select-all";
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

  const list = document.createElement("div");
  list.className = "global-list-rows";
  items.forEach((item, index) => {
    const row = document.createElement("div");
    row.className = "global-list-row";
    let label;
    if (checkClass) {
      label = document.createElement("label");
      label.className = "ban-word-row-label";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = item;
      input.className = checkClass;
      label.append(input, document.createTextNode(item));
    } else {
      label = document.createElement("span");
      label.className = "global-list-row-label";
      label.textContent = item;
    }
    const action = document.createElement("button");
    action.type = "button";
    action.className = "global-list-row-del";
    action.textContent = actionLabel;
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
    onAction: (word) => importBuiltinBanWord(word),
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

function clearBatchInput(input) {
  input.value = "";
}

async function saveGlobalBanWords(words, message) {
  if (accountSwitching || globalLoading.banWords) return;
  globalBanWordsData.global = await api.safePost("settings/global-ban-words", { words });
  clearBatchInput(els.globalBanWordsBatchInput);
  await loadGlobalBanWords();
  showToast(message);
}

async function removeGlobalBanWord(word) {
  if (!(await showConfirm(`确定删除禁词“${word}”吗？`))) return;
  try {
    await saveGlobalBanWords(
      globalBanWordsData.global.filter((item) => item !== word),
      "全局禁词已删除"
    );
  } catch (error) {
    showToast(error.message, "error");
  }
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
  if (!words) {
    return;
  }
  if (!(await showConfirm(`确定删除选中的 ${words.length} 个禁词吗？`))) return;
  try {
    const removed = new Set(words);
    await saveGlobalBanWords(
      globalBanWordsData.global.filter((word) => !removed.has(word)),
      `已删除 ${words.length} 个全局禁词`
    );
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function importBuiltinBanWord(word) {
  if (accountSwitching || globalLoading.banWords) return;
  try {
    globalBanWordsData.global = await api.safePost("settings/global-ban-words/import", { words: [word] });
    await loadGlobalBanWords();
    showToast("内置禁词已导入");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function importSelectedBanWords() {
  if (accountSwitching || globalLoading.banWords) return;
  const words = getCheckedValues(els.builtinBanWordsDisplay, "builtin-ban-word-check", "请先选择内置禁词");
  if (!words) {
    return;
  }
  try {
    await api.safePost("settings/global-ban-words/import", { words });
    await loadGlobalBanWords();
    showToast(`已导入 ${words.length} 个内置禁词`);
  } catch (error) {
    showToast(error.message, "error");
  }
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
  try {
    globalBanWordsData.global = await api.safePost("settings/global-ban-words/restore", {});
    await loadGlobalBanWords();
    showToast("已恢复内置禁词");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function loadGlobalLists(requestToken = accountSwitchToken) {
  setGlobalLoading("list", true);
  try {
    const data = await api.safeGet("settings/global-list");
    if (requestToken !== accountSwitchToken) {
      return;
    }
    globalListData = data;
    renderGlobalList();
    setGlobalLoading("list", false);
  } catch (error) {
    if (accountSwitching && requestToken === accountSwitchToken) throw error;
    showToast(error.message, "error");
  }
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
      const ok = await showConfirm(`确定删除 ${uid} 吗？`);
      if (!ok) return;
      const next = all.filter((_, i) => i !== shown[shownIndex].index);
      try {
        const saved = await api.safePost("settings/global-list", { type: listType, items: next });
        globalListData[listType] = Array.isArray(saved) ? saved : next;
        if (currentGlobalType === listType) renderGlobalList();
        showToast("已删除");
      } catch (error) {
        showToast(error.message, "error");
      }
    },
  });
}

async function removeSelectedGlobalList() {
  if (accountSwitching || globalLoading.list) return;
  const listType = currentGlobalType;
  const values = getCheckedValues(els.globalListDisplay, "global-list-check", "请先选择要删除的QQ号");
  if (!values) {
    return;
  }
  const ok = await showConfirm(`确定删除选中的 ${values.length} 个QQ号吗？`);
  if (!ok) {
    return;
  }
  const del = new Set(values);
  const next = (globalListData[listType] || []).filter((uid) => !del.has(uid));
  try {
    const saved = await api.safePost("settings/global-list", { type: listType, items: next });
    globalListData[listType] = Array.isArray(saved) ? saved : next;
    if (currentGlobalType === listType) renderGlobalList();
    showToast(`已删除 ${values.length} 个`);
  } catch (error) {
    showToast(error.message, "error");
  }
}

function showConfirm(message) {
  const account = currentAccount;
  const requestToken = accountSwitchToken;
  const listType = currentGlobalType;
  return new Promise((resolve) => {
    const overlay = document.createElement("div");
    overlay.className = "confirm-overlay";
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) {
        overlay.remove();
        resolve(false);
      }
    });

    const box = document.createElement("div");
    box.className = "confirm-box";

    const msg = document.createElement("p");
    msg.className = "confirm-message";
    msg.textContent = message;

    const actions = document.createElement("div");
    actions.className = "confirm-actions";

    const cancelBtn = document.createElement("button");
    cancelBtn.className = "ghost-button";
    cancelBtn.textContent = "取消";
    cancelBtn.addEventListener("click", () => {
      overlay.remove();
      resolve(false);
    });

    const confirmBtn = document.createElement("button");
    confirmBtn.className = "primary-button";
    confirmBtn.textContent = "确定";
    confirmBtn.addEventListener("click", () => {
      overlay.remove();
      resolve(account === currentAccount && requestToken === accountSwitchToken && listType === currentGlobalType);
    });

    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    box.appendChild(msg);
    box.appendChild(actions);
    overlay.appendChild(box);
    document.body.appendChild(overlay);
  });
}

async function overwriteGlobalList() {
  if (accountSwitching || globalLoading.list) return;
  const listType = currentGlobalType;
  const items = getBatchItems(els.globalListBatchInput);
  const ok = await showConfirm(`确定覆写全局${listType === "allow" ? "白名单" : "黑名单"}吗？`);
  if (!ok) return;
  try {
    const saved = await api.safePost("settings/global-list", {
      type: listType,
      items,
    });
    globalListData[listType] = Array.isArray(saved) ? saved : items;
    if (currentGlobalType === listType) {
      clearBatchInput(els.globalListBatchInput);
      renderGlobalList();
    }
    showToast(`全局${listType === "allow" ? "白名单" : "黑名单"}已覆写`);
  } catch (error) {
    showToast(error.message, "error");
  }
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
  const merged = [...existingItems, ...newItems];
  try {
    const saved = await api.safePost("settings/global-list", {
      type: listType,
      items: merged,
    });
    globalListData[listType] = Array.isArray(saved) ? saved : merged;
    if (currentGlobalType === listType) {
      clearBatchInput(els.globalListBatchInput);
      renderGlobalList();
    }
    const skipped = batchItems.length - newItems.length;
    const msg = skipped > 0 ? `已添加 ${newItems.length} 个（${skipped} 个重复已跳过）` : `已添加 ${newItems.length} 个`;
    showToast(msg);
  } catch (error) {
    showToast(error.message, "error");
  }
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

  els.saveGroupBtn.addEventListener("click", async () => {
    try {
      await saveGroupConfig();
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  els.resetGroupBtn.addEventListener("click", async () => {
    try {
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
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  let groupSearchTimer = null;
  els.groupSearchInput.addEventListener("input", () => {
    clearTimeout(groupSearchTimer);
    groupSearchTimer = setTimeout(filterAndRenderGroups, 150);
  });

  let globalListSearchTimer = null;
  els.globalListSearchInput?.addEventListener("input", () => {
    clearTimeout(globalListSearchTimer);
    globalListSearchTimer = setTimeout(() => {
      globalListKeyword = els.globalListSearchInput.value;
      renderGlobalList();
    }, 150);
  });

  els.groupForm.addEventListener("input", markFormDirty);
  els.groupForm.addEventListener("change", markFormDirty);

  els.viewTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      switchView(tab.dataset.view);
    });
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

  els.overwriteGlobalListBtn.addEventListener("click", async () => {
    try {
      await overwriteGlobalList();
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  els.appendGlobalListBtn.addEventListener("click", async () => {
    try {
      await appendGlobalList();
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  els.deleteSelectedListBtn.addEventListener("click", async () => {
    try {
      await removeSelectedGlobalList();
    } catch (error) {
      showToast(error.message, "error");
    }
  });

  els.appendGlobalBanWordsBtn.addEventListener("click", () => {
    appendGlobalBanWords().catch((error) => showToast(error.message, "error"));
  });
  els.overwriteGlobalBanWordsBtn.addEventListener("click", () => {
    overwriteGlobalBanWords().catch((error) => showToast(error.message, "error"));
  });
  els.deleteSelectedBanWordsBtn.addEventListener("click", removeSelectedGlobalBanWords);
  els.restoreBuiltinBanWordsBtn.addEventListener("click", restoreBuiltinBanWords);
  els.importSelectedBanWordsBtn.addEventListener("click", importSelectedBanWords);
  els.refreshPendingBtn.addEventListener("click", async () => {
    const data = await loadPendingApprovals();
    if (data) {
      showToast(`待审核队列已刷新（共 ${data.length} 条）`);
    }
  });
  els.clearStalePendingBtn.addEventListener("click", async () => {
    try {
      await clearStalePending();
    } catch (error) {
      showToast(error.message, "error");
    }
  });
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
