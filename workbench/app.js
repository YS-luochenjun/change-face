const runsList = document.querySelector("#runs");
const detail = document.querySelector("#detail");
const loading = document.querySelector("#loading");
const scope = document.querySelector("#scope");
const refresh = document.querySelector("#refresh");
let snapshot = { runs: [], requirements: [], presets: [] };
let selected;

const stateNames = {
  in_progress: "执行中", awaiting_codex_selection: "等待 Codex 选脸",
  review_required: "需要复核覆盖", no_match_in_samples: "采样未命中",
  preview_needs_quality_review: "已出片，等待画质检查",
  preview_needs_coverage_review: "已出片，等待覆盖复核",
  preview_failed_verification: "产物未通过校验", failed: "运行失败",
  risk_detected: "高置信命中", no_high_match_reported: "采样无高置信匹配",
  inconclusive: "无法确认", local_ready: "本地成片已复核", issues: "发现问题",
  no_target_in_review: "复核范围内没有可替换目标",
};
const stageNames = {
  preflight: "准备", sampling: "抽帧", face_detection: "分组", pfr: "PFR",
  planning: "目标整理", codex_selection: "选脸", render_preflight: "渲染预检",
  facefusion: "FaceFusion", assembly: "合成", verification: "校验", complete: "运行结束",
};
const labels = {
  female: "女", male: "男", child: "儿童", young: "青年", middle: "中年", older: "老年",
  east_asian: "东亚风格", deep: "深棕", fair: "浅肤色", olive: "暖橄榄",
  round: "圆润", oval: "椭圆", narrow: "窄脸", angular: "棱角",
};

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function stateName(run) {
  return stateNames[run.audit?.decision || run.state] || run.state;
}

function section(title) {
  const area = node("section", undefined, "detail-section");
  area.append(node("h3", title));
  return area;
}

function picture(url, alt) {
  const image = node("img");
  image.src = url;
  image.alt = alt;
  image.loading = "lazy";
  return image;
}

function showRun(run) {
  detail.replaceChildren();
  if (!run) {
    detail.append(node("p", "当前没有制作记录。", "muted"));
    return;
  }
  const order = snapshot.requirements.find(item => item.id === run.requirement_id);
  detail.append(node("p", run.simulation ? "本地演示 · 模拟 PFR" : "真实素材 · Fireplay PFR", "meta"),
    node("h2", [run.code || run.id, order?.title].filter(Boolean).join(" · ")),
    node("p", `${stateName(run)} · ${stageNames[run.stage] || run.stage}`));
  if (run.stale) detail.append(node("p", "工单版本已更新。这是旧版本的记录。", "muted"));
  const media = node("div", undefined, "media");
  const players = run.media.final ? [["final", "最终成片"]] : [["preview", "渲染结果"]];
  players.push(["source", "原片"], ["comparison", "同步对比 · 左原片 / 右成片"]);
  for (const [key, title] of players) {
    if (!run.media[key]) continue;
    const figure = node("figure", undefined, key === "comparison" ? "comparison" : undefined);
    const video = node("video");
    video.controls = true;
    video.preload = "metadata";
    video.src = run.media[key];
    video.setAttribute("aria-label", title);
    figure.append(video, node("figcaption", title));
    media.append(figure);
  }
  detail.append(media);
  const screening = section("PFR 与选脸");
  screening.append(node("p", `${run.shots ?? "—"} 镜头 · ${run.samples ?? "—"} 采样帧 · ${run.pfr_images ?? "—"} 张裁图 / ${run.pfr_batches ?? "—"} 批`, "muted"));
  for (const target of run.tracks) {
    const replacement = run.replacements[target.id];
    const track = node("div", undefined, "track");
    track.append(node("strong", `轨迹 ${target.id} · ${stateNames[target.state]} · 镜头 ${target.segments.join("、")}`));
    const thumbs = node("div", undefined, "track-media");
    if (run.media[`crop-${target.id}`]) thumbs.append(picture(run.media[`crop-${target.id}`], "PFR 命中帧"));
    if (run.media[`portrait-${target.id}`]) thumbs.append(picture(run.media[`portrait-${target.id}`], "替换头像"));
    track.append(thumbs, node("p", target.reasons.join(" / ") || "无回执", "muted"));
    if (replacement) track.append(node("p", `${replacement.preset_id || "随单头像"}${replacement.reason ? ` · ${replacement.reason}` : ""}`));
    screening.append(track);
  }
  if (run.audit) screening.append(node("p", run.audit.notes));
  if (run.technical_check !== null) screening.append(node("p", run.technical_check ? "脸区抽样校验通过" : "脸区抽样校验失败"));
  detail.append(screening);
  const timing = section("阶段用时");
  const times = Object.entries(run.timing).map(([stage, seconds]) => `${stageNames[stage] || stage} ${seconds} 秒`);
  if (run.selection_elapsed_seconds !== null) times.push(`选脸阶段墙钟 ${run.selection_elapsed_seconds} 秒`);
  timing.append(node("p", times.join(" / ") || "暂无计时", "muted"));
  detail.append(timing);
}

function showQueue() {
  const runs = snapshot.runs.filter(run => scope.value === "all" || (scope.value === "demo") === run.simulation);
  if (!runs.some(run => run.id === selected)) selected = runs[0]?.id;
  runsList.replaceChildren();
  for (const run of runs) {
    const button = node("button", undefined, "run");
    button.type = "button";
    button.setAttribute("aria-pressed", String(run.id === selected));
    button.append(node("strong", run.code || (run.simulation ? `演示 ${run.id.slice(-6)}` : run.id)),
      node("small", stateName(run)));
    button.addEventListener("click", () => {
      selected = run.id;
      for (const candidate of runsList.children) candidate.setAttribute("aria-pressed", String(candidate === button));
      showRun(run);
    });
    runsList.append(button);
  }
  showRun(runs.find(run => run.id === selected));
  const pending = snapshot.requirements.filter(order => !snapshot.runs.some(run => !run.stale && run.requirement_id === order.id));
  document.querySelector("#pending-box").hidden = scope.value === "demo" || !pending.length;
  document.querySelector("#pending").replaceChildren(...pending.map(order => node("li", [order.code, order.title].filter(Boolean).join(" · "))));
}

async function update() {
  refresh.disabled = true;
  loading.textContent = "正在读取本地记录…";
  try {
    const response = await fetch("/api/snapshot");
    if (!response.ok) throw new Error(String(response.status));
    snapshot = await response.json();
    showQueue();
    document.querySelector("#catalog-count").textContent = `${snapshot.presets.length} 张`;
    document.querySelector("#portraits").replaceChildren(...snapshot.presets.map(preset => {
      const figure = node("figure");
      const summary = [preset.presentation, preset.age, preset.look, preset.face_shape].map(value => labels[value]).filter(Boolean).join(" · ");
      figure.append(picture(`/portraits/${preset.id}`, preset.id), node("figcaption", `${preset.id} · ${summary}`));
      return figure;
    }));
    loading.textContent = `${snapshot.runs.length} 次运行`;
  } catch {
    loading.textContent = "读取失败。请确认本地工作台仍在运行后刷新。";
  } finally {
    refresh.disabled = false;
  }
}

scope.addEventListener("change", showQueue);
refresh.addEventListener("click", update);
update();
