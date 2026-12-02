"use strict";
const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const S = {
  catalog: null,
  dataset: null,
  episode: null,
  row: 0,
  rowData: null,
  datasetToken: 0,
  episodeToken: 0,
  frameToken: 0,
  page: 0,
  playing: false,
  groundingMode: "off",
  timer: null,
  debounce: null,
  controller: null,
  urls: [],
  frameIssues: [],
};
const number = (value, digits = 4) =>
  value === null || value === undefined || !Number.isFinite(Number(value))
    ? "未知"
    : Number(value).toLocaleString("en-US", { maximumFractionDigits: digits });
const success = (value) =>
  value === true ? "成功" : value === false ? "失败" : "未知";
const objectId = (value) =>
  value === undefined
    ? "重启服务后可见"
    : value === null
      ? "未标注"
      : typeof value === "object"
        ? JSON.stringify(value)
        : String(value);
const node = (tag, text = "", className = "") => {
  const n = document.createElement(tag);
  n.textContent = text;
  if (className) n.className = className;
  return n;
};
function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.classList.add("icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG, "use");
  use.setAttribute("href", `/icons.svg#icon-${name}`);
  svg.append(use);
  return svg;
}
function svgNode(tag, attrs = {}, text) {
  const n = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text !== undefined) n.textContent = text;
  return n;
}
function error(id, message) {
  $(id).textContent = message || "";
  $(id).hidden = !message;
}
async function request(path, signal) {
  const response = await fetch(path, { signal });
  let body;
  try {
    body = await response.json();
  } catch (_) {
    throw new Error(`HTTP ${response.status}: 无法读取服务响应`);
  }
  if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
  return body;
}
function endpoint(path, extra = {}) {
  return (
    path +
    "?" +
    new URLSearchParams({
      dataset: S.dataset.id,
      episode: S.episode.id,
      ...extra,
    })
  );
}
function selectionHash(push = false) {
  if (!S.dataset) return;
  const p = new URLSearchParams({ dataset: S.dataset.id });
  if (S.episode) {
    p.set("episode", S.episode.id);
    p.set("row", S.row);
  }
  history[push ? "pushState" : "replaceState"](null, "", "#" + p);
}
function pause() {
  S.playing = false;
  clearTimeout(S.timer);
  $("play").replaceChildren(icon("play"), node("span", "播放"));
}
function resetFrames() {
  pause();
  S.frameToken++;
  if (S.controller) S.controller.abort();
  for (const url of S.urls) URL.revokeObjectURL(url);
  S.urls = [];
  S.rowData = null;
  $("time-label").textContent = "等待当前帧数据";
  $("frame-flags").textContent = "";
  for (const kind of ["state", "action"]) $(kind + "-current").textContent = "";
}
function metric(label, value, note) {
  const block = node("div", "", "metric");
  block.append(
    node("div", label, "metric-label"),
    node("div", value, "metric-value"),
    node("div", note, "metric-note"),
  );
  return block;
}

function framePercentile(sortedFrames, percent) {
  const rank = (sortedFrames.length - 1) * percent;
  const lower = sortedFrames[Math.floor(rank / 100)];
  const upper = sortedFrames[Math.ceil(rank / 100)];
  return lower + (upper - lower) * (rank % 100) / 100;
}

function outlierGroup(label, threshold, episodes) {
  const group = node("div");
  group.append(node("div", `${label}（${number(threshold, 2)} 帧）· ${episodes.length} 条`, "metric-label"));
  const list = node("div", "", "outlier-list");
  for (const episode of episodes) {
    const button = node("button", `#${episode.id} · ${number(episode.frames, 0)} 帧`);
    button.type = "button";
    button.setAttribute("aria-label", `查看 Episode ${episode.id}，${episode.frames} 帧`);
    button.addEventListener("click", () => {
      selectEpisode(episode.id);
      $("explorer").scrollIntoView({ block: "start" });
    });
    list.append(button);
  }
  group.append(list);
  return group;
}

function renderDatasetMetrics(data) {
  const lengths = data.episodes.map((episode) => episode.frames).sort((a, b) => a - b);
  const total = lengths.reduce((sum, frames) => sum + frames, 0);
  $("metrics").replaceChildren(
    metric("Episode", number(lengths.length, 0), "索引条目"),
    metric("帧数", number(total, 0), "所有 episode 长度之和"),
    metric("平均帧数", lengths.length ? number(total / lengths.length, 2) : "—", "帧 / episode"),
    metric("中位数帧数", lengths.length ? number(framePercentile(lengths, 50), 1) : "—", "P50"),
    metric("采样率", number(data.fps, 2), "Hz · 详见数据口径"),
    metric("状态 / 动作", "…", "选择 episode 后读取"),
  );
  $("length-outliers").hidden = !lengths.length;
  if (!lengths.length) return;
  const p05 = framePercentile(lengths, 5);
  const p95 = framePercentile(lengths, 95);
  $("length-outlier-groups").replaceChildren(
    outlierGroup("低于 P05", p05, data.episodes.filter((e) => e.frames < p05)),
    outlierGroup("高于 P95", p95, data.episodes.filter((e) => e.frames > p95)),
  );
}

function renderCatalog() {
  const search = $("dataset-search").value.toLowerCase(),
    format = $("format-filter").value;
  const all = S.catalog.datasets,
    visible = all.filter(
      (d) =>
        (!format || d.format === format) &&
        `${d.name} ${d.path}`.toLowerCase().includes(search),
    );
  $("dataset-count").textContent = `${visible.length} / ${all.length} 个数据集`;
  $("dataset-list").replaceChildren();
  $("dataset-list").setAttribute("aria-busy", "false");
  for (const d of visible) {
    const b = node("button", "", "dataset-item");
    b.type = "button";
    b.setAttribute("aria-current", String(S.dataset?.id === d.id));
    b.title = d.path;
    b.append(node("div", d.name, "dataset-name"));
    const sub = node("div", "", "dataset-sub");
    sub.append(
      node("span", d.format === "lerobot" ? "LeRobot" : "KVDB", "badge"),
      node(
        "span",
        d.episodes === null ? "按需读取" : `${number(d.episodes, 0)} episodes`,
      ),
    );
    if (d.error) sub.append(node("span", "元数据异常"));
    b.append(sub);
    b.addEventListener("click", () => selectDataset(d.id));
    $("dataset-list").append(b);
  }
  if (!visible.length && all.length)
    $("dataset-list").append(node("p", "没有匹配的数据集", "muted"));
}
async function loadCatalog(refresh = false) {
  resetFrames();
  $("refresh").disabled = true;
  error("fatal", "");
  $("connection").textContent = "正在扫描";
  try {
    S.catalog = await request("/api/catalog" + (refresh ? "?refresh=1" : ""));
    const roots = S.catalog.roots;
    const rootPath = $("root-path");
    rootPath.textContent = roots.length === 1 ? roots[0] : `${roots.length} 个扫描目录`;
    rootPath.title = roots.join("\n");
    renderCatalog();
    $("connection").textContent =
      `${S.catalog.datasets.length} 个数据集 · 按需检查`;
    $("empty").hidden = !!S.catalog.datasets.length;
    $("workspace").hidden = !S.catalog.datasets.length;
    if (S.catalog.errors.length) error("fatal", S.catalog.errors.join("\n"));
    if (S.catalog.datasets.length) {
      const p = new URLSearchParams(location.hash.slice(1));
      const selected =
        S.catalog.datasets.find((d) => d.id === p.get("dataset")) ||
        S.catalog.datasets[0];
      await selectDataset(selected.id, p.get("episode"), p.get("row"), false);
    }
  } catch (e) {
    error("fatal", `无法读取目录：${e.message}`);
    $("connection").textContent = "连接失败";
  } finally {
    $("refresh").disabled = false;
  }
}
async function selectDataset(
  id,
  desiredEpisode = null,
  desiredRow = 0,
  push = true,
) {
  const token = ++S.datasetToken;
  S.episodeToken++;
  resetFrames();
  S.episode = null;
  const summary = S.catalog.datasets.find((d) => d.id === id);
  S.dataset = summary;
  renderCatalog();
  $("workspace").hidden = false;
  $("episode-content").hidden = true;
  $("episode-loading").hidden = false;
  $("distribution").hidden = true;
  $("dataset-title").textContent = summary.name;
  $("dataset-path").textContent = summary.path;
  $("format-badge").textContent =
    summary.format === "lerobot" ? "LeRobot" : "KVDB";
  $("version").textContent = summary.version || "打包视频 + 标签";
  $("metrics").replaceChildren(
    metric("Episode", "…", "正在读取索引"),
    metric("帧数", "…", "元数据"),
    metric("平均帧数", "…", "帧 / episode"),
    metric("中位数帧数", "…", "P50"),
    metric("采样率", "…", "Hz"),
    metric("状态 / 动作", "…", "维度"),
  );
  $("dataset-notes").hidden = true;
  $("length-outliers").hidden = true;
  $("dataset-issues").replaceChildren();
  error("episode-error", "");
  $("quality-count").textContent = "等待检查";
  $("issue-list").replaceChildren();
  try {
    const data = await request(
      "/api/dataset?" + new URLSearchParams({ dataset: id }),
    );
    if (token !== S.datasetToken) return;
    S.dataset = data;
    renderCatalog();
    renderDatasetMetrics(data);
    $("dataset-notes").replaceChildren(
      ...data.notes.map((text) => node("p", text)),
    );
    $("dataset-notes").hidden = !data.notes.length;
    $("metadata").textContent = JSON.stringify(data.metadata, null, 2);
    $("dataset-issues").replaceChildren(
      ...data.issues.map((item) =>
        node("p", item.message, `notice ${item.severity}`),
      ),
    );
    $("dataset-issues").hidden = !data.issues.length;
    $("episode-select").replaceChildren(
      ...data.episodes.map((e) => {
        const o = node("option", `Episode ${e.id} · ${e.frames} 帧`);
        o.value = e.id;
        return o;
      }),
    );
    S.page = 0;
    $("episode-search").value = "";
    $("episode-filter").value = "";
    renderEpisodeTable();
    if (!data.episodes.length) {
      $("episode-loading").hidden = true;
      error("episode-error", "这个数据集没有可读取的 episode。");
      selectionHash(push);
      return;
    }
    const selected =
      data.episodes.find((e) => String(e.id) === String(desiredEpisode)) ||
      data.episodes[0];
    await selectEpisode(selected.id, Number(desiredRow) || 0, push);
  } catch (e) {
    if (token !== S.datasetToken) return;
    $("episode-loading").hidden = true;
    error(
      "episode-error",
      `数据集读取失败：${e.message}。可以选择其他数据集，修复源文件后刷新。`,
    );
  }
}

async function selectEpisode(id, row = 0, push = true) {
  const token = ++S.episodeToken;
  resetFrames();
  S.frameIssues = [];
  $("episode-loading").hidden = false;
  $("episode-content").hidden = true;
  $("distribution").hidden = true;
  error("episode-error", "");
  $("episode-select").value = id;
  try {
    const data = await request(
      "/api/episode?" +
        new URLSearchParams({ dataset: S.dataset.id, episode: id }),
    );
    if (token !== S.episodeToken) return;
    S.episode = data;
    S.row = 0;
    const index = S.dataset.episodes.findIndex((e) => e.id === data.id);
    if (index >= 0) {
      S.dataset.episodes[index].success = data.success;
      S.dataset.episodes[index].object_id = data.object_id;
    }
    $("prev-episode").disabled = index <= 0;
    $("next-episode").disabled = index >= S.dataset.episodes.length - 1;
    $("episode-meta").replaceChildren(
      node("span", `${number(data.frames, 0)} 帧`),
      node("span", `${number(data.frames / data.fps, 2)} 秒`),
      node("span", `${data.cameras.length} 路相机`),
      node("span", `成功标记：${success(data.success)}`),
      node("span", `object_id: ${objectId(data.object_id)}`),
    );
    const dimensions = $("metrics").lastElementChild;
    dimensions.replaceChildren(
      node("div", "状态 / 动作", "metric-label"),
      node(
        "div",
        `${data.state_names.length} / ${data.action_names.length}`,
        "metric-value",
      ),
      node("div", "完整原始维度", "metric-note"),
    );
    $("camera-grid").replaceChildren(
      ...data.cameras.map((camera) => {
        const card = node("article", "", "camera");
        card.dataset.camera = camera;
        const head = node("div", "", "camera-head");
        head.append(
          icon("camera"),
          node("span", camera.replace("observation.images.", "")),
        );
        const screen = node("div", "", "camera-screen");
        const img = document.createElement("img");
        img.alt = `${camera} 当前帧`;
        img.hidden = true;
        const message = node("p", "正在读取图像…", "camera-message");
        screen.append(img, message);
        const views = data.grounding_views || (data.grounding_view ? { track: data.grounding_view } : {});
        const modes = ["track", "sf", "fix"].filter((mode) => views[mode]?.camera === camera);
        if (modes.length) {
          const overlay = svgNode("svg", { class: "grounding-overlay", "aria-hidden": "true" });
          const toggle = node("button", "", "grounding-toggle");
          toggle.type = "button";
          toggle.dataset.modes = modes.join(" ");
          toggle.addEventListener("click", () => {
            S.groundingMode = toggle.dataset.nextMode;
            renderGrounding();
          });
          head.append(toggle);
          screen.append(overlay);
        }
        card.append(head, screen);
        return card;
      }),
    );
    renderGrounding();
    if (!data.cameras.length)
      $("camera-grid").append(
        node("p", "没有发现相机字段或视频键。", "notice"),
      );
    for (const kind of ["state", "action"]) {
      const names = data[kind + "_names"];
      $(kind + "-dim").replaceChildren(
        ...names.map((name, i) => {
          const option = node("option", name);
          option.value = i;
          return option;
        }),
      );
      $(kind + "-dim").disabled = !names.length;
    }
    $("frame-range").max = Math.max(0, data.frames - 1);
    $("frame-number").max = Math.max(0, data.frames - 1);
    $("frame-total").textContent = `/ ${Math.max(0, data.frames - 1)}`;
    for (const name of [
      "play",
      "prev-frame",
      "next-frame",
      "frame-range",
      "frame-number",
    ])
      $(name).disabled = !data.frames;
    $("curve-note").textContent = data.curve_sampled
      ? "长轨迹曲线等距抽样至最多 1,200 行；拖动滑块仍读取原始精确行。"
      : "曲线包含当前 episode 的全部行。点击曲线可跳转对应帧。";
    $("download-csv").href = endpoint("/api/episode.csv");
    renderIssues();
    renderTraces();
    renderStatsOptions();
    renderEpisodeTable();
    $("episode-loading").hidden = true;
    $("episode-content").hidden = false;
    $("distribution").hidden = false;
    selectionHash(push);
    await setFrame(Math.max(0, Math.min(row, data.frames - 1)));
  } catch (e) {
    if (token !== S.episodeToken) return;
    $("episode-loading").hidden = true;
    error(
      "episode-error",
      `Episode ${id} 读取失败：${e.message}。可切换其他 episode。`,
    );
    $("quality-count").textContent = "读取失败";
  }
}

function renderIssues() {
  const items = [
    ...(S.dataset?.issues || []),
    ...(S.episode?.issues || []),
    ...S.frameIssues,
  ];
  $("quality-count").textContent = items.length
    ? `${items.length} 项提示`
    : "字段检查完成";
  $("issue-list").replaceChildren();
  if (!items.length) {
    $("issue-list").append(
      node(
        "p",
        "已检查当前轨迹的字段、数值与索引，未发现上述结构问题；视频按当前帧读取。",
        "quality-ok",
      ),
    );
    return;
  }
  for (const item of items) {
    const row = node("div", "", "issue-item");
    row.append(
      node(
        "span",
        { error: "错误", warning: "警告", info: "说明" }[item.severity] ||
          "说明",
        `issue-level ${item.severity}`,
      ),
      node("p", item.message),
    );
    if (item.row !== null && item.row !== undefined) {
      const button = node("button", `定位行 ${item.row}`);
      button.type = "button";
      button.addEventListener("click", () => {
        pause();
        setFrame(item.row);
        $("explorer").scrollIntoView({ block: "start" });
      });
      row.append(button);
    }
    $("issue-list").append(row);
  }
}
function updatePosition(row) {
  S.row = row;
  $("frame-range").value = row;
  $("frame-number").value = row;
  updateCursors();
  selectionHash();
}
async function imageFor(camera, row, signal) {
  const response = await fetch(endpoint("/api/frame", { row, camera }), {
    signal,
  });
  if (!response.ok) {
    const data = await response.json();
    throw new Error(data.error || "图像读取失败");
  }
  const url = URL.createObjectURL(await response.blob());
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    return { camera, url };
  } catch (e) {
    URL.revokeObjectURL(url);
    throw e;
  }
}
function renderGrounding() {
  const labels = { track: "Track", sf: "SF", fix: "Fix", off: "关闭" };
  for (const toggle of $("camera-grid").querySelectorAll(".grounding-toggle")) {
    const card = toggle.closest(".camera");
    const modes = toggle.dataset.modes.split(" ");
    const mode = modes.includes(S.groundingMode) ? S.groundingMode : "off";
    const cycle = ["off", ...modes];
    const next = cycle[(cycle.indexOf(mode) + 1) % cycle.length];
    toggle.textContent = `Grounding GT · ${labels[mode]}`;
    toggle.title = `点击切换到${labels[next]}`;
    toggle.dataset.mode = mode;
    toggle.dataset.nextMode = next;
    const overlay = card.querySelector(".grounding-overlay");
    overlay.replaceChildren();
    if (mode === "off" || card.classList.contains("has-error") || card.querySelector("img").hidden) continue;
    const view = S.episode.grounding_views?.[mode] || S.episode.grounding_view;
    overlay.setAttribute("viewBox", `0 0 ${view.width} ${view.height}`);
    const boxes = S.rowData?.grounding_boxes_by_mode?.[mode] ||
      (mode === "track" ? S.rowData?.grounding_boxes : []);
    for (const { id, label, xyxy: [x, y, right, bottom] } of boxes || []) {
      overlay.append(
        svgNode("rect", { x, y, width: right - x, height: bottom - y }),
        svgNode("text", { x, y: Math.max(16, y - 4) }, `${label} #${id}`),
      );
    }
  }
}

async function setFrame(row) {
  if (!S.episode || !S.episode.frames) return;
  row = Math.max(0, Math.min(Math.round(row), S.episode.frames - 1));
  updatePosition(row);
  const token = ++S.frameToken;
  if (S.controller) S.controller.abort();
  S.controller = new AbortController();
  const signal = S.controller.signal;
  $("frame-status").textContent = "正在读取当前帧…";
  const rows = request(endpoint("/api/row", { row }), signal);
  const images = Promise.allSettled(
    S.episode.cameras.map((camera) => imageFor(camera, row, signal)),
  );
  try {
    const [rowResult, imageResult] = await Promise.allSettled([rows, images]);
    const results = imageResult.status === "fulfilled" ? imageResult.value : [];
    if (token !== S.frameToken || rowResult.status === "rejected") {
      for (const result of results)
        if (result.status === "fulfilled")
          URL.revokeObjectURL(result.value.url);
      if (token === S.frameToken && rowResult.status === "rejected")
        throw rowResult.reason;
      return;
    }
    const data = rowResult.value;
    S.rowData = data;
    S.frameIssues = [];
    for (const url of S.urls) URL.revokeObjectURL(url);
    S.urls = [];
    results.forEach((result, i) => {
      const camera = S.episode.cameras[i];
      const card = [...$("camera-grid").children].find(
        (c) => c.dataset.camera === camera,
      );
      if (!card) return;
      if (result.status === "fulfilled") {
        S.urls.push(result.value.url);
        card.querySelector("img").src = result.value.url;
        card.querySelector("img").hidden = false;
        card.querySelector(".camera-message").hidden = true;
        card.classList.remove("has-error");
      } else {
        card.classList.add("has-error");
        const message = result.reason?.message || "图像读取失败";
        card.querySelector(".camera-message").textContent = message;
        card.querySelector(".camera-message").hidden = false;
        S.frameIssues.push({
          severity: "error",
          row,
          message: `${camera}: ${message}`,
        });
      }
    });
    renderGrounding();
    $("time-label").textContent =
      `行 ${row} · frame_index ${number(data.frame_index, 0)} · index ${number(data.index, 0)} · ${number(data.timestamp, 4)} s`;
    const flag = Object.entries(data.flags).map(
      ([name, value]) => `${name}: ${value === null ? "未知" : String(value)}`,
    );
    $("frame-flags").textContent = flag.join(" · ") || "没有逐帧标记";
    $("frame-status").textContent = S.frameIssues.length
      ? "部分画面不可读"
      : "画面与字段已同步";
    renderRow();
    renderIssues();
  } catch (e) {
    if (e.name !== "AbortError" && token === S.frameToken) {
      $("frame-status").textContent = `读取失败：${e.message}`;
      pause();
    }
  }
}
function renderRow() {
  if (!S.rowData || !S.episode) return;
  const data = S.rowData,
    d = S.episode;
  for (const kind of ["state", "action"]) {
    const index = Number($(kind + "-dim").value);
    const value = data[kind][index];
    $(kind + "-current").textContent = d[kind + "_names"].length
      ? `行 ${S.row} · ${d[kind + "_names"][index]} = ${number(value, 7)}`
      : "源数据未提供此字段";
  }
  const names = [
    ...d.state_names,
    ...d.action_names.filter((name) => !d.state_names.includes(name)),
  ];
  $("row-values").replaceChildren(
    ...names.map((name) => {
      const tr = node("tr");
      const si = d.state_names.indexOf(name),
        ai = d.action_names.indexOf(name);
      tr.append(
        node("td", name, "mono"),
        node("td", si < 0 ? "—" : number(data.state[si], 8), "mono"),
        node("td", ai < 0 ? "—" : number(data.action[ai], 8), "mono"),
      );
      return tr;
    }),
  );
  $("raw-row").textContent = JSON.stringify(
    {
      frame_index: data.frame_index,
      index: data.index,
      timestamp: data.timestamp,
      episode_success: data.episode_success,
      object_id: data.object_id,
      flags: data.flags,
      ...(data.pose ? { pose: data.pose } : { fields: data.fields }),
    },
    null,
    2,
  );
}

function axisNumber(value, span) {
  const digits = Math.max(
    0,
    Math.min(8, Math.ceil(-Math.log10(Math.abs(span) || 1)) + 1),
  );
  return number(value, digits);
}
function chartBase(container, ymin, ymax, xmax, xlabel) {
  container.replaceChildren();
  const width = Math.max(320, container.clientWidth),
    height = 224,
    m = { l: 86, r: 15, t: 17, b: 38 };
  if (ymin === ymax) {
    const pad = Math.max(Math.abs(ymin) * 0.05, 0.5);
    ymin -= pad;
    ymax += pad;
  }
  const x = (value) =>
      m.l + ((width - m.l - m.r) * value) / (xmax > 0 ? xmax : 1),
    y = (value) =>
      height - m.b - ((height - m.b - m.t) * (value - ymin)) / (ymax - ymin);
  const svg = svgNode("svg", {
    viewBox: `0 0 ${width} ${height}`,
    role: "presentation",
  });
  container.append(svg);
  for (let i = 0; i < 4; i++) {
    const value = ymin + ((ymax - ymin) * i) / 3;
    svg.append(
      svgNode("line", {
        x1: m.l,
        x2: width - m.r,
        y1: y(value),
        y2: y(value),
        class: "grid",
      }),
      svgNode(
        "text",
        { x: m.l - 8, y: y(value) + 4, "text-anchor": "end", class: "tick" },
        axisNumber(value, ymax - ymin),
      ),
    );
  }
  for (let i = 0; i < 4; i++) {
    const value = (xmax * i) / 3;
    svg.append(
      svgNode(
        "text",
        { x: x(value), y: height - 17, "text-anchor": "middle", class: "tick" },
        number(value, 1),
      ),
    );
  }
  svg.append(
    svgNode(
      "text",
      { x: width - m.r, y: height - 1, "text-anchor": "end", class: "tick" },
      xlabel,
    ),
  );
  return { svg, x, y, width, height, m, ymin, ymax };
}
function renderTraces() {
  if (!S.episode) return;
  for (const kind of ["state", "action"]) {
    const d = S.episode,
      index = Number($(kind + "-dim").value),
      container = $(kind + "-trace"),
      stat = d[kind + "_stats"][index];
    if (!stat || !stat.finite) {
      container.replaceChildren(
        node("div", "没有可绘制的有限数值", "chart-empty"),
      );
      continue;
    }
    const { svg, x, y, width, height, m } = chartBase(
      container,
      stat.min,
      stat.max,
      Math.max(0, d.frames - 1),
      "帧序号",
    );
    let path = "",
      move = true;
    d[kind].forEach((values, i) => {
      const value = values[index];
      if (value === null) {
        move = true;
        return;
      }
      path += `${move ? "M" : "L"}${x(d.rows[i]).toFixed(2)},${y(value).toFixed(2)} `;
      move = false;
    });
    svg.append(
      svgNode("path", { d: path, class: "curve", stroke: `var(--${kind})` }),
    );
    const cursor = svgNode("line", {
      x1: x(S.row),
      x2: x(S.row),
      y1: m.t,
      y2: height - m.b,
      class: "cursor",
      "data-cursor": "1",
      "data-max": Math.max(1, d.frames - 1),
      "data-left": m.l,
      "data-right": width - m.r,
    });
    svg.append(cursor);
    const hit = svgNode("rect", {
      x: m.l,
      y: m.t,
      width: width - m.l - m.r,
      height: height - m.t - m.b,
      class: "hit-area",
    });
    hit.addEventListener("click", (event) => {
      const bounds = svg.getBoundingClientRect();
      const px = ((event.clientX - bounds.left) * width) / bounds.width;
      pause();
      setFrame(((px - m.l) / (width - m.l - m.r)) * Math.max(0, d.frames - 1));
    });
    svg.append(hit);
  }
  renderRow();
}
function updateCursors() {
  for (const cursor of document.querySelectorAll("[data-cursor]")) {
    const x =
      Number(cursor.dataset.left) +
      ((Number(cursor.dataset.right) - Number(cursor.dataset.left)) * S.row) /
        Number(cursor.dataset.max);
    cursor.setAttribute("x1", x);
    cursor.setAttribute("x2", x);
  }
}
function renderStatsOptions() {
  if (!S.episode) return;
  const kind = $("stat-kind").value,
    names = S.episode[kind + "_names"];
  $("stat-dim").replaceChildren(
    ...names.map((name, index) => {
      const option = node("option", name);
      option.value = index;
      return option;
    }),
  );
  $("stat-dim").disabled = !names.length;
  renderStats();
}
function renderStats() {
  if (!S.episode) return;
  const kind = $("stat-kind").value,
    all = S.episode[kind + "_stats"],
    stat = all[Number($("stat-dim").value)];
  $("stat-summary").replaceChildren();
  $("stat-table").replaceChildren();
  for (const item of all) {
    const tr = node("tr");
    for (const value of [
      item.name,
      number(item.finite, 0),
      number(item.nonfinite, 0),
      number(item.mean),
      number(item.std),
      number(item.min),
      number(item.max),
    ])
      tr.append(node("td", value));
    $("stat-table").append(tr);
  }
  if (!stat || !stat.finite) {
    $("histogram").replaceChildren(
      node("div", "没有可用的数值分布", "chart-empty"),
    );
    $("hist-title").textContent = "数值直方图";
    return;
  }
  $("hist-title").textContent = stat.name;
  for (const [name, value] of [
    ["有限值", number(stat.finite, 0)],
    ["NaN / Inf", number(stat.nonfinite, 0)],
    ["均值", number(stat.mean, 6)],
    ["总体标准差", number(stat.std, 6)],
    ["最小", number(stat.min, 6)],
    ["最大", number(stat.max, 6)],
  ]) {
    const pair = node("div");
    pair.append(node("dt", name), node("dd", value));
    $("stat-summary").append(pair);
  }
  const counts = stat.histogram.counts,
    edges = stat.histogram.edges,
    span = edges.at(-1) - edges[0],
    max = Math.max(1, ...counts);
  const { svg, x, y, height, m } = chartBase(
    $("histogram"),
    0,
    max,
    span,
    "原始数值",
  );
  // Replace offset-axis ticks with the original data values.
  const bottom = [...svg.querySelectorAll("text")].filter(
    (t) => t.getAttribute("y") === String(height - 17),
  );
  bottom.forEach(
    (t, i) => (t.textContent = axisNumber(edges[0] + (span * i) / 3, span)),
  );
  counts.forEach((count, i) => {
    const rect = svgNode("rect", {
      x: x(edges[i] - edges[0]) + 1,
      y: y(count),
      width: Math.max(
        1,
        x(edges[i + 1] - edges[0]) - x(edges[i] - edges[0]) - 2,
      ),
      height: height - m.b - y(count),
      fill: `var(--${kind})`,
    });
    rect.append(
      svgNode(
        "title",
        {},
        `${number(edges[i])} 至 ${number(edges[i + 1])}：${count} 帧`,
      ),
    );
    svg.append(rect);
  });
}
function renderEpisodeTable() {
  if (!Array.isArray(S.dataset?.episodes)) return;
  const text = $("episode-search").value.toLowerCase(),
    filter = $("episode-filter").value;
  const episodes = S.dataset.episodes.filter(
    (e) =>
      `${e.id} ${e.task}`.toLowerCase().includes(text) &&
      (!filter ||
        (filter === "unknown"
          ? e.success === null
          : String(e.success) === filter)),
  );
  const pages = Math.max(1, Math.ceil(episodes.length / 20));
  S.page = Math.min(S.page, pages - 1);
  $("episode-table").replaceChildren();
  for (const e of episodes.slice(S.page * 20, S.page * 20 + 20)) {
    const tr = node("tr");
    if (S.episode?.id === e.id) tr.classList.add("selected");
    const td = node("td");
    const b = node("button", String(e.id));
    b.type = "button";
    b.addEventListener("click", () => {
      selectEpisode(e.id);
      $("explorer").scrollIntoView({ block: "start" });
    });
    td.append(b);
    tr.append(
      td,
      node("td", objectId(e.object_id), "mono"),
      node("td", number(e.frames, 0)),
      node("td", number(e.frames / S.dataset.fps, 2) + " s"),
      node("td", success(e.success)),
      node("td", e.task || "未填写"),
    );
    $("episode-table").append(tr);
  }
  if (!episodes.length) {
    const tr = node("tr"),
      td = node("td", "没有匹配的 episode");
    td.colSpan = 6;
    tr.append(td);
    $("episode-table").append(tr);
  }
  $("page-label").textContent =
    `${episodes.length} 条 · ${S.page + 1} / ${pages} 页`;
  $("page-prev").disabled = S.page <= 0;
  $("page-next").disabled = S.page >= pages - 1;
}
async function playTick() {
  if (!S.playing || !S.episode) return;
  if (S.row >= S.episode.frames - 1) {
    pause();
    return;
  }
  const started = performance.now();
  await setFrame(
    Math.min(
      S.episode.frames - 1,
      S.row +
        Math.max(1, Math.round((S.episode.fps / 4) * Number($("speed").value))),
    ),
  );
  if (S.playing)
    S.timer = setTimeout(
      playTick,
      Math.max(0, 250 - (performance.now() - started)),
    );
}
function themeChanged() {
  const theme = $("theme").value;
  if (theme === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("pace-data-tools-theme", theme);
  } catch (_) {}
  renderTraces();
  renderStats();
}
try {
  const theme = localStorage.getItem("pace-data-tools-theme");
  if (["light", "dark"].includes(theme)) {
    $("theme").value = theme;
    document.documentElement.dataset.theme = theme;
  }
} catch (_) {}
$("theme").addEventListener("change", themeChanged);
$("refresh").addEventListener("click", () => loadCatalog(true));
for (const id of ["dataset-search", "format-filter"])
  $(id).addEventListener("input", renderCatalog);
$("episode-select").addEventListener("change", () =>
  selectEpisode(Number($("episode-select").value)),
);
for (const [id, step] of [
  ["prev-episode", -1],
  ["next-episode", 1],
])
  $(id).addEventListener("click", () => {
    const index = S.dataset.episodes.findIndex((e) => e.id === S.episode?.id);
    const ep = S.dataset.episodes[index + step];
    if (ep) selectEpisode(ep.id);
  });
for (const [id, step] of [
  ["prev-frame", -1],
  ["next-frame", 1],
])
  $(id).addEventListener("click", () => {
    pause();
    setFrame(S.row + step);
  });
$("frame-range").addEventListener("input", () => {
  pause();
  const row = Number($("frame-range").value);
  updatePosition(row);
  clearTimeout(S.debounce);
  S.debounce = setTimeout(() => setFrame(row), 65);
});
$("frame-number").addEventListener("change", () => {
  pause();
  setFrame(Number($("frame-number").value));
});
$("play").addEventListener("click", () => {
  if (S.playing) pause();
  else {
    S.playing = true;
    $("play").replaceChildren(icon("pause"), node("span", "暂停"));
    playTick();
  }
});
$("state-dim").addEventListener("change", () => {
  const name = S.episode?.state_names[Number($("state-dim").value)],
    matched = S.episode?.action_names.indexOf(name);
  if (matched >= 0) $("action-dim").value = matched;
  renderTraces();
});
$("action-dim").addEventListener("change", renderTraces);
$("stat-kind").addEventListener("change", renderStatsOptions);
$("stat-dim").addEventListener("change", renderStats);
for (const id of ["episode-search", "episode-filter"])
  $(id).addEventListener("input", () => {
    S.page = 0;
    renderEpisodeTable();
  });
$("page-prev").addEventListener("click", () => {
  S.page--;
  renderEpisodeTable();
});
$("page-next").addEventListener("click", () => {
  S.page++;
  renderEpisodeTable();
});
document.addEventListener("keydown", (event) => {
  if (
    ["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(
      document.activeElement?.tagName,
    ) ||
    !S.episode
  )
    return;
  if (event.code === "Space") {
    event.preventDefault();
    $("play").click();
  } else if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
    event.preventDefault();
    pause();
    setFrame(
      S.row + (event.key === "ArrowLeft" ? -1 : 1) * (event.shiftKey ? 10 : 1),
    );
  }
});
window.addEventListener("popstate", () => {
  const p = new URLSearchParams(location.hash.slice(1));
  if (
    p.get("dataset") &&
    S.catalog?.datasets.some((d) => d.id === p.get("dataset"))
  )
    selectDataset(p.get("dataset"), p.get("episode"), p.get("row"), false);
});
let resizeTimer;
new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    renderTraces();
    renderStats();
  }, 100);
}).observe($("main"));
loadCatalog();
