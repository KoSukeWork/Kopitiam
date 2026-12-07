// 一览和聊天切换时保留输入、附件以及聊天滚动位置。
let boardOpen = false, boardEpoch = 0, boardRequest = null, boardChatTop = 0, boardRenderKey = "";
const chatDrafts = new Map();

function chatKey(name = selected, group = selectedGroup) {
  return group === null ? "agent:" + (name || "") : "group:" + group;
}

function beginChatSwitch(name, group) {
  const key = chatKey();
  if (key === chatKey(name, group)) {
    closeBoard();
    closeHidden();
    closeSide();
    return false;
  }
  chatDrafts.set(key, {
    text: $("text").value, to: $("to").value, files: pendingFiles,
    scrollTop: boardOpen ? boardChatTop : $("stream").scrollTop,
  });
  closeBoard(false);
  return true;
}

function restoreChatDraft() {
  const draft = chatDrafts.get(chatKey());
  $("text").value = draft?.text || "";
  $("to").value = draft?.to ?? (selected || "");
  pendingFiles = draft?.files ?? [];
  autosize();
  renderChips();
  return draft?.scrollTop ?? null;
}

function openBoard() {
  if (boardOpen) { closeSide(); return; }
  closeHidden();
  hideMentions();
  boardChatTop = $("stream").scrollTop;
  boardOpen = true;
  boardEpoch++;
  $("main").classList.add("board-open");
  $("boardPage").hidden = false;
  $("boardBtn").setAttribute("aria-current", "page");
  closeSide();
  $("boardBack").focus();
  loadBoard();
}

function closeBoard(restoreChat = true) {
  if (!boardOpen) return;
  boardOpen = false;
  boardEpoch++;
  $("boardPage").hidden = true;
  $("main").classList.remove("board-open");
  $("boardBtn").removeAttribute("aria-current");
  if (restoreChat) {
    $("stream").scrollTop = boardChatTop;
    autosize();
    if (selectedGroup) loadGroupHistory(selectedGroup);
  }
}

function renderBoardBadge(value) {
  const count = Number(value) || 0;
  const badge = $("boardBadge");
  badge.textContent = count ? String(count) : "";
  badge.hidden = !count;
  $("boardBtn").setAttribute("aria-label", count ? "一览，" + count + " 个要你处理" : "一览");
  document.title = count ? "(" + count + ") kopitiam" : "kopitiam";
}

async function loadBoard() {
  if (!boardOpen || document.hidden || restartRequired || boardRequest === boardEpoch) return;
  const epoch = boardEpoch;
  boardRequest = epoch;
  try {
    const data = await api("/api/board");
    if (epoch !== boardEpoch) return;
    if (!Array.isArray(data.agents)) {
      boardFeedback(data.message || "一览暂时不可用。", true);
      return;
    }
    renderBoardBadge(data.needs_you);
    renderBoard(data);
  } catch {
    if (epoch === boardEpoch) boardFeedback("连不上 kopitiam web。", true);
  } finally {
    if (boardRequest === epoch) boardRequest = null;
  }
}

function boardFeedback(message, failed = false) {
  const box = $("boardFeedback");
  box.textContent = message;
  box.hidden = !message;
  box.classList.toggle("failed", failed);
}

function boardAge(milliseconds) {
  const minutes = Math.max(0, Math.floor((Date.now() - milliseconds) / 60000));
  if (minutes < 1) return null;
  if (minutes < 60) return minutes + " 分钟";
  if (minutes < 1440) return Math.floor(minutes / 60) + " 小时";
  return Math.floor(minutes / 1440) + " 天";
}

function boardActivity(agent) {
  if (!agent.online) return ["没开", "offline"];
  const state = agent.activity;
  if (state?.busy === true) {
    if (state.source === "transcript") return ["可能在跑", "estimated"];
    const age = state.since ? boardAge(state.since * 1000) : null;
    return [age ? "在跑 " + age : "在跑", "busy"];
  }
  return state?.busy === false ? ["闲着", "idle"] : ["不确定", "unknown"];
}

const boardStatuses = {
  offline: "打开后说「看一下聊天室」", manual: "只能手动", disabled: "没在叫",
  limited: "来回超上限", failed: "叫醒失败", unread: "叫了没读", delivered: "已交给它",
  missed: "漏叫", new: "刚到", waiting: "等它忙完", receiving: "等它接收", clear: "无积压",
};

function boardChat(agent, group = agent.oldest_group) {
  if (group && groupsById[group]) selectGroup(group);
  else select(agent.name);
}

function boardRow(agent, data) {
  const row = el("article", "board-row" + (agent.needs_you ? " needs" : ""));
  const person = el("div", "board-person");
  const face = avatar(agent.name, agent.online, false, agent.kind);
  const identity = el("div", "board-identity");
  const name = el("button", "board-name", agent.name);
  name.type = "button";
  name.onclick = (event) => { event.stopPropagation(); boardChat(agent); };
  const folder = String(agent.cwd || "").split(/[\\/]/).filter(Boolean).at(-1);
  const description = agent.title || folder || kindLabel(agent.kind);
  const subtitle = el("div", "board-subtitle", description);
  subtitle.title = description;
  identity.append(name, subtitle);
  person.append(face, identity);

  const work = el("div", "board-work");
  const [label, tone] = boardActivity(agent);
  const activity = el("span", "board-activity " + tone);
  activity.append(el("span", "board-dot"), el("span", "", label));
  const status = el("span", "board-state", boardStatuses[agent.status] || "");
  work.append(activity, status);

  const detail = el("div", "board-detail");
  if (agent.unread_count) {
    const age = boardAge(Date.parse(agent.oldest_at));
    const mentions = el("div", "board-mentions");
    mentions.append(el("strong", "", agent.unread_count + " 条"), el("span", "", age ? " · 最早 " + age + "前" : " · 刚刚"));
    detail.append(mentions, el("div", "board-faint", "来自 " + agent.senders.map(shown).join("、")));
    if (agent.groups.length) {
      const groups = el("div", "board-groups");
      for (const group of agent.groups) {
        const link = el("button", "board-group", group.title || "群聊 " + group.id);
        link.type = "button";
        link.onclick = (event) => { event.stopPropagation(); boardChat(agent, group.id); };
        groups.append(link);
      }
      detail.append(groups);
    }
  }
  if (agent.broadcast_count) detail.append(el("div", "board-faint", "群发 " + agent.broadcast_count + " 条未读"));
  let reason = agent.reason || agent.note;
  if (agent.status === "disabled") {
    reason = !data.running ? "自动唤醒没在运行" : data.paused ? "自动唤醒已暂停" : "这个 agent 的自动唤醒已关闭";
  }
  if (agent.status === "missed") reason = "感知模块看过这批消息，尚未叫醒";
  if (reason) detail.append(el("div", "board-faint board-reason", reason));

  const actions = el("div", "board-actions");
  actions.onclick = (event) => event.stopPropagation();
  if (agent.can_wake) {
    const wake = el("button", "btn board-wake", agent.wake_pending ? "已提交" : "叫醒");
    wake.type = "button";
    wake.disabled = agent.wake_pending;
    wake.onclick = async () => {
      wake.disabled = true;
      try {
        const out = await post("/api/board/wake", {name: agent.name});
        boardFeedback(out.ok ? "已提交叫醒请求 · " + agent.name : out.message || "叫醒请求失败。", !out.ok);
        if (out.ok) { wake.textContent = "已提交"; loadBoard(); }
        else wake.disabled = false;
      } catch {
        boardFeedback("叫醒请求失败，连不上 kopitiam web。", true);
        wake.disabled = false;
      }
    };
    actions.append(wake);
  }
  if (agent.status === "manual" || agent.status === "offline") {
    const copy = el("button", "btn", "复制提示");
    copy.type = "button";
    copy.title = "复制「看一下聊天室」";
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText("看一下聊天室");
        boardFeedback("已复制「看一下聊天室」");
      } catch { boardFeedback("请复制这句话：看一下聊天室", true); }
    };
    actions.append(copy);
    if (agent.open_url) {
      const open = el("a", "btn", "打开对话");
      open.href = agent.open_url;
      actions.append(open);
    }
  }
  row.append(person, work, detail, actions);
  row.onclick = () => boardChat(agent);
  return row;
}

function renderBoard(data) {
  const key = JSON.stringify(data) + "|" + Math.floor(Date.now() / 60000);
  if (key === boardRenderKey) return;
  boardRenderKey = key;
  const summary = $("boardSummary");
  const mode = !data.running ? "没在运行" : data.paused ? "暂停" : "运行中";
  const busy = data.agents.filter(agent => agent.activity?.busy === true).length;
  const wakeStatus = el("span", "board-overview " + (mode === "运行中" ? "busy" : "unknown"));
  wakeStatus.append(el("span", "board-dot"), el("span", "", "自动唤醒 " + mode));
  summary.replaceChildren(wakeStatus, el("span", "board-summary-count", busy + " 个在跑"),
    el("span", "board-summary-count " + (data.needs_you ? "needs" : ""), data.needs_you + " 个要你处理"));

  const urgent = data.agents.filter(agent => agent.needs_you)
    .sort((a, b) => a.oldest_at.localeCompare(b.oldest_at));
  const working = [], waiting = [], clear = [];
  for (const agent of data.agents) {
    if (agent.needs_you) continue;
    if (agent.status === "waiting") waiting.push(agent);
    else if (agent.activity?.busy === true) working.push(agent);
    else if (agent.unread_count) waiting.push(agent);
    else clear.push(agent);
  }
  const list = $("boardRows");
  const idleOpen = list.querySelector(".board-idle")?.open;
  list.replaceChildren();
  for (const [title, items] of [["要你处理", urgent], ["在跑", working], ["已交给它 / 刚到", waiting]]) {
    if (!items.length && title !== "要你处理") continue;
    const section = el("section", "board-section");
    const heading = el("h2", "", title);
    heading.append(el("span", "board-count", String(items.length)));
    section.append(heading);
    if (items.length) section.append(...items.map(agent => boardRow(agent, data)));
    else section.append(el("p", "board-empty", "目前没有需要你处理的点名消息。"));
    list.append(section);
  }
  const idle = el("details", "board-idle board-section");
  idle.open = !!idleOpen;
  const header = el("summary", "", "闲着、无积压");
  header.append(el("span", "board-count", String(clear.length)));
  idle.append(header);
  if (clear.length) idle.append(...clear.map(agent => boardRow(agent, data)));
  else idle.append(el("p", "board-empty", "暂无会话。"));
  list.append(idle);
}

$("boardBtn").onclick = openBoard;
$("boardBack").onclick = () => closeBoard();
$("boardMenu").onclick = () => $("menuBtn").click();
