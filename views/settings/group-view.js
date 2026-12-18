const ROLE_BADGE_META = {
  owner: { icon: "主", text: "群主" },
  admin: { icon: "管", text: "管理员" },
  member: { icon: "员", text: "成员" },
  unknown: { icon: "？", text: "未知" },
};

const DEFAULT_GROUP_LABELS = {
  __default__: "全局默认配置",
  __account_default__: "本账号默认配置",
};

function groupDisplayName(group) {
  return group?.group_name || DEFAULT_GROUP_LABELS[group?.group_id] || `群 ${group?.group_id || ""}`;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function buildGroupRoleBadge(group) {
  // 默认配置是模板，没有身份概念，不出徽标
  if (group?.is_default_group) {
    return null;
  }
  const role = String(group?.bot_role || "").toLowerCase();
  const meta = ROLE_BADGE_META[role];
  if (!meta) {
    return null;
  }

  const badge = el("span", `group-role-badge ${role}`);
  badge.append(el("span", `group-role-icon ${role}`, meta.icon), el("span", "", meta.text));
  return badge;
}

function formatMemberText(group) {
  const member = Number(group?.member_count) || 0;
  const max = Number(group?.max_member_count) || 0;
  if (max > 0) {
    return `${member}/${max} 人`;
  }
  if (member > 0) {
    return `${member} 人`;
  }
  return "";
}

const FALLBACK_AVATAR =
  "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='96' height='96' viewBox='0 0 96 96'><rect width='96' height='96' rx='24' fill='%23e8c49a'/><text x='48' y='56' text-anchor='middle' font-size='34' fill='%23824f1f' font-family='Arial'>D</text></svg>";

export function renderGroupCards({
  root,
  groups,
  currentGroupId,
  onSelect,
  emptyText = "当前没有可显示的群。",
}) {
  root.innerHTML = "";

  if (!groups.length) {
    root.classList.add("empty-state");
    root.textContent = emptyText;
    return;
  }

  root.classList.remove("empty-state");

  const fragment = document.createDocumentFragment();
  const showSections = groups.some((group) => group.is_default_group);
  let currentSection = null;

  groups.forEach((group) => {
    if (showSections) {
      const section = group.is_default_group ? "template" : "chat";
      if (section !== currentSection) {
        fragment.appendChild(el("div", "group-section-title", section === "template" ? "默认配置" : "群聊"));
        currentSection = section;
      }
    }

    const card = el("article", "group-card");
    card.dataset.groupId = String(group.group_id ?? "");
    card.classList.toggle("is-active", group.group_id === currentGroupId);

    const avatar = el("img", "group-card-avatar");
    avatar.src = group.avatar || FALLBACK_AVATAR;
    // qlogo 挂了/群号无效时回退占位图，避免破图图标（只换一次，防止循环）
    avatar.onerror = () => {
      if (!avatar.src.startsWith("data:")) {
        avatar.src = FALLBACK_AVATAR;
      }
    };
    avatar.alt = `${groupDisplayName(group)} 群头像`;
    avatar.loading = "lazy";
    avatar.decoding = "async";

    const title = el("div", "group-card-title");
    title.appendChild(el("div", "group-card-name", groupDisplayName(group)));
    const roleBadge = buildGroupRoleBadge(group);
    if (roleBadge) {
      title.appendChild(roleBadge);
    }

    const [idText, infoText] = group.is_account_default_group
      ? ["本账号", "仅本账号使用"]
      : group.is_default_group
        ? ["全局", "所有账号共用"]
        : [String(group.group_id), formatMemberText(group)];

    const subline = el("div", "group-card-subline");
    subline.appendChild(el("span", "group-card-id", idText));
    if (infoText) {
      subline.appendChild(el("span", "", infoText));
    }

    const main = el("div", "group-card-main");
    main.append(title, subline);
    card.append(avatar, main);
    fragment.appendChild(card);
  });

  // 事件委托：整表共用一个点击监听器，避免逐卡绑定
  root.onclick = (e) => {
    const card = e.target instanceof Element ? e.target.closest(".group-card") : null;
    if (!card || !root.contains(card)) {
      return;
    }
    onSelect?.(card.dataset.groupId);
  };

  root.appendChild(fragment);
}

export function renderGroupDetailHeader(els, payload) {
  const info = payload.group_info || {};
  els.currentGroupName.textContent = groupDisplayName({
    group_name: info.group_name,
    group_id: payload.group_id,
  });
  if (els.currentGroupMeta) {
    const memberText = formatMemberText(info);
    const groupId = payload.group_id && !payload.is_default_group ? `群号 ${payload.group_id}` : "";
    els.currentGroupMeta.textContent = [groupId, memberText ? `人数 ${memberText}` : ""].filter(Boolean).join(" · ");
  }
}
