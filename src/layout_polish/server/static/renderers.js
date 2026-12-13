/* Structured result card renderers (DOM-only, XSS-safe, plain Chinese labels). */
(function (global) {
  "use strict";

  const DECOUPLE_LABELS = {
    TOO_FAR: "电容偏远",
    MISSING_CAP: "缺少去耦电容",
    UNROUTED: "未布线",
    REVERSED_ORDER: "先芯片后电容",
    DAISY_CHAIN: "多电容串联",
    GND_VIA_TOO_FAR: "地过孔偏远",
    MISSING_GND_VIA: "缺少地过孔",
  };

  const CHAMFER_SKIP_LABELS = {
    ANCHORED_ON_PAD: "焊盘锚点",
    ANCHORED_ON_VIA: "过孔锚点",
    MULTI_BRANCH_JUNCTION: "多分支节点",
    UNSPLIT_TEE_JUNCTION: "连续线T点",
    CLEARANCE_CONFLICT: "间距受限",
    SEGMENT_TOO_SHORT: "线段过短",
    LOCKED_TRACK: "已锁定走线",
    ACUTE_EXCLUDED: "已排除锐角",
    DEGENERATE_ANGLE: "角度受限",
    SEGMENT_SHIFTED: "相邻联动跳过",
    MISSING_SEGMENT: "图元缺失",
  };

  const SILK_REASON_LABELS = {
    PAD_OVERLAP: "压焊盘",
    SILK_OVERLAP: "丝印互叠",
    OUT_OF_BOARD: "出板框",
    NON_STANDARD_ANGLE: "倒字朝向",
    ORIENTATION_UNIFIED: "统一朝向",
    PROXIMITY_OPTIMIZED: "贴近器件",
    BODY_AVOIDANCE: "避让器件本体",
    UNDERSIZED_TEXT: "字号过小",
    FONT_NORMALIZED: "统一字高",
    STROKE_NORMALIZED: "统一线宽",
    NEIGHBOR_NUDGE: "邻域避让",
    REPACK: "全局重排",
  };

  const PIN_SKIP_LABELS = {
    EXISTING_LABEL: "已有相同丝印",
    NO_CLEAR_SLOT: "周围空间受限",
    EMPTY_LABEL: "未识别功能名",
  };

  const DIFF_STATUS_LABELS = {
    OK: "通过",
    WARN: "线长超差",
    UNROUTED: "未布线",
  };

  const GND_TOPOLOGY_LABELS = {
    UNIFIED_GND: "统一地平面",
    MULTI_GND: "显式多地系统",
    NO_GND: "未命名地网",
  };

  const EDA_MODE_LABELS = {
    HALF_OFFLINE: "半离线模式",
    OFFLINE: "全离线模式",
    ONLINE: "在线模式",
  };

  const PROJECT_SOURCE_LABELS = {
    "live-canvas": "实时直连",
    "eda-session": "当前打开",
    recent: "最近添加",
    samples: "内置示例",
  };

  const EVAL_STATUS_LABELS = {
    PASS: ["全部通过", "ok"],
    PARTIAL: ["部分通过", "warn"],
    FAIL: ["未通过", "err"],
    SKIPPED_UNCONFIGURED: ["待配 Key", ""],
    SKIPPED_LOCAL_UNAVAILABLE: ["待启服务", ""],
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function badge(text, tone) {
    return el("span", "badge" + (tone ? " " + tone : ""), text);
  }

  // LC-11: "unverified" is a distinct state — the group was applied but
  // the after-snapshot could not be captured, so the apply is unverified.
  // It must not render as a plain green "已应用到画布" badge.
  function liveStateBadgeText(meta, res) {
    if (!meta.live_mode) return res.dry_run ? "预览" : "已写回";
    if (meta.live_applied === "unverified") return "已提交但未验证";
    // R2-09/R2-10: APPLIED_VERIFIED is geometry-only — when pours were
    // requested the badge must say so instead of a plain "已应用到画布".
    if (
      meta.live_apply_state === "APPLIED_VERIFIED" &&
      meta.live_apply_result &&
      meta.live_apply_result.poursVerified === false
    ) {
      return "已应用到画布 · 铺铜未验证（仅几何已验证）";
    }
    return meta.live_applied ? "已应用到画布" : "画布直连预览";
  }

  function liveStateBadgeTone(meta, res) {
    if (!meta.live_mode) return res.dry_run ? "warn" : "ok";
    if (meta.live_applied === "unverified") return "warn";
    return meta.live_applied ? "ok" : "warn";
  }

  function metricRow(label, sub, pillText, tone) {
    const row = el("div", "metric-row");
    const left = el("div", "metric-name");
    left.appendChild(el("span", "", label));
    if (sub) left.appendChild(el("span", "metric-sub", sub));
    row.appendChild(left);
    row.appendChild(badge(pillText, tone));
    return row;
  }

  function finiteCoord(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function bboxCenter(bbox) {
    if (!Array.isArray(bbox) || bbox.length < 4) return null;
    const x1 = finiteCoord(bbox[0]);
    const y1 = finiteCoord(bbox[1]);
    const x2 = finiteCoord(bbox[2]);
    const y2 = finiteCoord(bbox[3]);
    if (x1 === null || y1 === null || x2 === null || y2 === null) return null;
    return [Number(((x1 + x2) * 0.5).toFixed(2)), Number(((y1 + y2) * 0.5).toFixed(2))];
  }

  function detailsList(summaryText, items, actions) {
    if (!items || !items.length) return null;
    const det = el("details", "card-details");
    det.appendChild(el("summary", "", summaryText));
    const list = el("div", "detail-list");
    const canJump = Boolean(actions && typeof actions.jumpToCoords === "function");
    items.forEach((entry) => {
      if (entry && typeof entry === "object") {
        const x = finiteCoord(entry.x_mil);
        const y = finiteCoord(entry.y_mil);
        const row = el("div", "detail-item" + (canJump && x !== null && y !== null ? " is-jumpable" : ""));
        row.appendChild(el("span", "detail-item-text", entry.text || ""));
        if (canJump && x !== null && y !== null) {
          const jumpLabel = entry.label || entry.text || "问题点";
          const btn = el("button", "jump-btn", "⌖ 定位");
          btn.type = "button";
          btn.title = "点击在嘉立创画布跳转到 (" + x + ", " + y + " mil)";
          const doJump = (e) => {
            if (e) e.stopPropagation();
            actions.jumpToCoords(x, y, jumpLabel);
          };
          btn.addEventListener("click", doJump);
          row.addEventListener("click", doJump);
          row.appendChild(btn);
        }
        list.appendChild(row);
      } else {
        list.appendChild(el("div", "detail-item", entry));
      }
    });
    det.appendChild(list);
    return det;
  }

  function rawJsonDetails(data) {
    const det = el("details", "card-details");
    det.appendChild(el("summary", "", "查看技术详情（JSON）"));
    det.appendChild(el("pre", "raw-json", JSON.stringify(data, null, 2)));
    return det;
  }

  function formatCounts(mapObj, dict) {
    return Object.entries(mapObj || {})
      .map(([k, v]) => (dict[k] || k) + " " + v)
      .join(" · ");
  }

  function deriveRecommendations(b) {
    const recs = [];
    const silk = b.M1_silkscreen_audit || {};
    const ang = b.M2_right_acute_angles || {};
    const dec = b.M3_decoupling_audit || {};
    const diffs = b.M4_diff_pairs || [];
    const gnd = b.M5_ground_system || {};

    const silkConf = silk.total_conflict_count || 0;
    const silkIssues = silk.total_issue_count || 0;
    if (silkIssues > 0) {
      const silkParts = [];
      if (silk.pad_overlap_count) silkParts.push("压焊盘 " + silk.pad_overlap_count);
      if (silk.silk_overlap_count) silkParts.push("丝印互叠 " + silk.silk_overlap_count);
      if (silk.out_of_board_count) silkParts.push("出板框 " + silk.out_of_board_count);
      if (silk.non_standard_angle_count) silkParts.push("倒字朝向 " + silk.non_standard_angle_count);
      if (silk.undersized_text_count) silkParts.push("字号偏小 " + silk.undersized_text_count);
      recs.push({
        mode: "auto",
        priority: silkConf > 0 ? "P0" : "P1",
        title: silkConf > 0 ? "自动重排丝印，消除 " + silkConf + " 处空间冲突" : "统一规范 " + silkIssues + " 处丝印朝向与字号",
        reason: (silkParts.length ? "检测到 " + silkParts.join(" · ") + "，" : "") + "可自动无碰撞重排，贴近所属器件并尽量统一朝向。",
        action: { kind: "run", command: "silkscreen", options: {}, dry_run: true, button_label: "一键预览丝印重排" },
      });
    }
    const angTot = ang.total || 0;
    const rightCnt = ang.right_angle_count || 0;
    const chamferableCnt = ang.chamferable_count !== undefined ? ang.chamferable_count : angTot;
    const branchCnt = ang.branch_acute_count || Math.max(0, angTot - chamferableCnt);
    if (chamferableCnt > 0) {
      const freeAcute = Math.max(0, chamferableCnt - rightCnt);
      const includeAcute = freeAcute > 0;
      recs.push({
        mode: "auto",
        priority: includeAcute ? "P0" : "P1",
        title: includeAcute
          ? "安全 45° 自动倒角，修复 " + rightCnt + " 处直角与 " + freeAcute + " 处锐角拐点"
          : "安全 45° 自动倒角，修复 " + rightCnt + " 处直角走线",
        reason: "在异网间距安全区内自动切 45° 斜角，自动避让异网焊盘/过孔并跳过多分支分叉节点。",
        action: { kind: "run", command: "chamfer", options: { include_acute: includeAcute }, dry_run: true, button_label: "一键预览 45° 倒角" },
      });
    } else if (angTot > 0) {
      recs.push({
        mode: "manual",
        priority: "P1",
        title: "人工复核 " + (branchCnt || angTot) + " 处分叉锐角（酸蚀陷阱）",
        reason: "当前无自由 2 线直角拐点，检出项均为 3 线以上分叉锐角，不宜自动倒角；建议改为 T 型引出或补泪滴。",
        action: { kind: "advise", focus: "M2", button_label: "生成锐角整改建议" },
      });
    }
    if ((dec.issue_count || 0) > 0) {
      const counts = dec.counts_by_type || {};
      const severe = (counts.REVERSED_ORDER || 0) + (counts.MISSING_CAP || 0);
      recs.push({
        mode: "manual",
        priority: severe > 0 ? "P0" : "P1",
        title: "整改 " + dec.issue_count + " 处芯片去耦电容布局与走线拓扑",
        reason: "发现 " + (formatCounts(counts, DECOUPLE_LABELS) || "去耦告警") + "；可一键生成逐引脚整改方案。",
        action: { kind: "advise", focus: "M3", button_label: "生成去耦整改方案" },
      });
    }
    const badDiffs = diffs.filter((d) => d.status !== "OK");
    if (badDiffs.length) {
      recs.push({
        mode: "manual",
        priority: "P0",
        title: "调整 " + badDiffs.length + " 组差分对等长",
        reason: "建议对短线局部蛇形绕线等长，点击生成具体网络绕线建议。",
        action: { kind: "advise", focus: "M4", button_label: "生成等长绕线建议" },
      });
    }
    const m5Count = gnd.issue_count || (gnd.warnings || []).length;
    if (m5Count > 0) {
      recs.push({
        mode: "manual",
        priority: (gnd.error_count || 0) > 0 ? "P0" : "P1",
        title: "处理 " + m5Count + " 项地回流平面与功能分区问题",
        reason: String(((gnd.warnings || [])[0]) || "检查电源参考层覆盖率与跨分割走线"),
        action: { kind: "advise", focus: "M5", button_label: "生成 M5 地平面整改方案" },
      });
    }
    if (!recs.length) {
      recs.push({
        mode: "auto",
        priority: "P2",
        title: "体检全部通过，可执行官方工程格式校验",
        reason: "建议打板前做一次格式完整性校验。",
        action: { kind: "run", command: "validate", options: {}, dry_run: false, button_label: "执行格式校验" },
      });
    }
    return recs;
  }

  function renderAudit(res, meta, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    const schStats = res.schematic_stats;
    (res.boards || []).forEach((b) => {
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", (b.pcb_title || res.project || "PCB") + " · 全面体检"));
      const headRight = el("div", "card-head-right");
      if (meta && meta.live_mode) {
        headRight.appendChild(badge("实时画布", "ok"));
      }
      if (schStats) {
        headRight.appendChild(badge(".esch2 网表", "accent"));
      }
      const st = b.stats || {};
      headRight.appendChild(badge((st.components || 0) + " 器件", ""));
      head.appendChild(headRight);
      card.appendChild(head);

      const stats = el("div", "stats-row");
      stats.appendChild(el("span", "", "导线 " + (st.tracks || 0)));
      stats.appendChild(el("span", "", "· 过孔 " + (st.vias || 0)));
      stats.appendChild(el("span", "", "· 铺铜 " + (st.pours || 0)));
      stats.appendChild(el("span", "", "· 网络 " + (st.nets || 0)));
      if (schStats) {
        stats.appendChild(el("span", "", "· 原理图网络 " + (schStats.nets || 0)));
      }
      card.appendChild(stats);

      const silk = b.M1_silkscreen_audit || {};
      const ang = b.M2_right_acute_angles || {};
      const dec = b.M3_decoupling_audit || {};
      const diffs = b.M4_diff_pairs || [];
      const diffAudit = b.M4_diff_pair_audit || {};
      const gnd = b.M5_ground_system || {};
      const diffWarns = diffs.filter((d) => d.status !== "OK").length;

      const list = el("div", "metric-list");
      const silkConf = silk.total_conflict_count || 0;
      const silkAngleCnt = silk.non_standard_angle_count || 0;
      const silkSmallCnt = silk.undersized_text_count || 0;
      const silkPill =
        silkConf > 0
          ? silkConf + " 冲突"
          : silkAngleCnt > 0
            ? silkAngleCnt + " 倒字"
            : silkSmallCnt > 0
              ? silkSmallCnt + " 字偏小"
              : "通过";
      const silkTone = silkConf > 0 ? "err" : (silkAngleCnt > 0 || silkSmallCnt > 0) ? "warn" : "ok";
      list.appendChild(
        metricRow(
          "丝印冲突 (M1)",
          "压焊盘 " + (silk.pad_overlap_count || 0)
            + " · 互叠 " + (silk.silk_overlap_count || 0)
            + " · 出板框 " + (silk.out_of_board_count || 0),
          silkPill,
          silkTone
        )
      );
      const angTot = ang.total || 0;
      const angChamf = ang.chamferable_count !== undefined ? ang.chamferable_count : angTot;
      const angBranch = ang.branch_acute_count || 0;
      const angSub =
        angBranch > 0
          ? "直角 " + (ang.right_angle_count || 0) + " · 锐角 " + (ang.acute_count || 0) + "（可倒角 " + angChamf + " · 分叉 " + angBranch + "）"
          : "直角 " + (ang.right_angle_count || 0) + " · 锐角 " + (ang.acute_count || 0);
      list.appendChild(
        metricRow(
          "直角/锐角走线 (M2)",
          angSub,
          angTot > 0 ? angTot + " 处" : "通过",
          angTot > 0 ? "warn" : "ok"
        )
      );
      const decCnt = dec.issue_count || 0;
      const decTypes = formatCounts(dec.counts_by_type, DECOUPLE_LABELS);
      list.appendChild(
        metricRow(
          "去耦电容拓扑 (M3)",
          decTypes || "已检 " + (dec.checked_ic_pins || 0) + " 个电源引脚",
          decCnt > 0 ? decCnt + " 告警" : "通过",
          decCnt > 0 ? "warn" : "ok"
        )
      );
      const impCnt = diffAudit.implicit_pair_count || 0;
      const exclCnt = diffAudit.excluded_analog_count || 0;
      let diffSub = diffs.length ? "已识别 " + diffs.length + " 组" : "未检测到差分对";
      if (impCnt > 0) diffSub += "（含隐式 " + impCnt + "）";
      if (exclCnt > 0) diffSub += " · 排除运放误报 " + exclCnt;
      list.appendChild(
        metricRow(
          "差分对等长 (M4)",
          diffSub,
          diffWarns > 0 ? diffWarns + " 超差" : diffs.length ? "通过" : "无",
          diffWarns > 0 ? "warn" : diffs.length ? "ok" : ""
        )
      );

      const m5Topo = GND_TOPOLOGY_LABELS[gnd.ground_topology] || "地系统";
      const m5Parts = [m5Topo];
      if (gnd.power_module_count) m5Parts.push("电源模块 " + gnd.power_module_count);
      if (gnd.split_crossing_count) m5Parts.push("跨缝 " + gnd.split_crossing_count);
      if (gnd.domain_mixing_count) m5Parts.push("混排 " + gnd.domain_mixing_count);
      if ((gnd.bridge_components || []).length) m5Parts.push("单点桥接 " + gnd.bridge_components.length);
      const m5Issues = gnd.issue_count !== undefined ? gnd.issue_count : (gnd.warnings || []).length;
      const m5Errors = gnd.error_count || 0;
      list.appendChild(
        metricRow(
          "电源与地回流 (M5)",
          m5Parts.join(" · "),
          m5Errors > 0 ? m5Errors + " 严重" : m5Issues > 0 ? m5Issues + " 告警" : "通过",
          m5Errors > 0 ? "err" : m5Issues > 0 ? "warn" : "ok"
        )
      );
      card.appendChild(list);

      const detailLines = [];
      ((silk.samples || {}).out_of_board || []).slice(0, 4).forEach((s) => {
        const ctr = s.x_mil !== undefined ? [s.x_mil, s.y_mil] : bboxCenter(s.bbox_mil);
        detailLines.push({
          text: "[丝印出板框] " + s.designator + "：" + (s.detail || "超出板框安全边界"),
          x_mil: ctr ? ctr[0] : null,
          y_mil: ctr ? ctr[1] : null,
          label: "M1 出板框 " + s.designator,
        });
      });
      ((silk.samples || {}).pad_overlaps || []).slice(0, 4).forEach((s) => {
        detailLines.push({
          text: "[丝印压焊盘] " + s.designator + " 压住 " + (s.pad || "焊盘"),
          x_mil: s.x_mil,
          y_mil: s.y_mil,
          label: "M1 压焊盘 " + s.designator,
        });
      });
      ((silk.samples || {}).silk_overlaps || []).slice(0, 3).forEach((s) => {
        detailLines.push({
          text: "[丝印互叠] " + s.a + " 与 " + s.b + " 重叠",
          x_mil: s.x_mil,
          y_mil: s.y_mil,
          label: "M1 互叠 " + s.a + "/" + s.b,
        });
      });
      (ang.samples || []).slice(0, 5).forEach((a) => {
        const kind = a.severity === "ACUTE" ? "锐角" : "直角";
        const tag = a.is_branch ? "·分叉" : "";
        detailLines.push({
          text: "[M2 " + kind + tag + "] " + (a.net || "走线") + " L" + a.layerId + " " + a.angle_deg + "° (" + a.x_mil + ", " + a.y_mil + " mil)",
          x_mil: a.x_mil,
          y_mil: a.y_mil,
          label: "M2 " + kind + " " + (a.net || ""),
        });
      });
      (dec.samples || []).slice(0, 5).forEach((d) => {
        const kind = DECOUPLE_LABELS[d.issue] || d.issue || "去耦告警";
        const loc = d.ic + (d.pin ? "." + d.pin : "");
        detailLines.push({
          text: "[去耦·" + kind + "] " + loc + " (" + d.net + ")" + (d.detail ? " " + d.detail : ""),
          x_mil: d.x_mil,
          y_mil: d.y_mil,
          label: "M3 " + loc,
        });
      });
      diffs.forEach((d) => {
        const stLabel = DIFF_STATUS_LABELS[d.status] || d.status;
        const srcTag = d.source && d.source !== "rules" ? "[" + d.source + "] " : "";
        const segs = (d.coupling && Array.isArray(d.coupling.decoupled_segments)) ? d.coupling.decoupled_segments : [];
        let firstPt = null;
        if (segs.length && Array.isArray(segs[0].start_mil) && Array.isArray(segs[0].end_mil)) {
          firstPt = [
            Number(((segs[0].start_mil[0] + segs[0].end_mil[0]) * 0.5).toFixed(2)),
            Number(((segs[0].start_mil[1] + segs[0].end_mil[1]) * 0.5).toFixed(2)),
          ];
        }
        detailLines.push({
          text: "[差分对·" + stLabel + "] " + srcTag + d.pos_net + " / " + d.neg_net + " 线长差 " + d.skew_mm + "mm（" + d.pos_length_mm + " / " + d.neg_length_mm + "mm）",
          x_mil: firstPt ? firstPt[0] : null,
          y_mil: firstPt ? firstPt[1] : null,
          label: "M4 " + d.pos_net + "/" + d.neg_net,
        });
        segs.slice(0, 3).forEach((sg) => {
          if (Array.isArray(sg.start_mil) && Array.isArray(sg.end_mil)) {
            const mx = Number(((sg.start_mil[0] + sg.end_mil[0]) * 0.5).toFixed(2));
            const my = Number(((sg.start_mil[1] + sg.end_mil[1]) * 0.5).toFixed(2));
            detailLines.push({
              text: "[M4 差分分叉] " + d.pos_net + "/" + d.neg_net + " L" + sg.layerId + " 解耦段 " + sg.length_mm + "mm（最大间距 " + sg.max_spacing_mm + "mm）",
              x_mil: mx,
              y_mil: my,
              label: "M4 差分分叉 " + d.pos_net,
            });
          }
        });
      });
      (diffAudit.excluded_analog_pairs || []).forEach((ex) => {
        detailLines.push("[M4 去误报] 排除 " + ex.pos_net + " / " + ex.neg_net + "：" + (ex.reason || "模拟运放输入"));
      });
      (gnd.power_modules || []).forEach((pm) => {
        const ctr = bboxCenter(pm.bbox_mil);
        detailLines.push({
          text: "[M5 电源·" + pm.status + "] " + pm.designator + "(" + (pm.model || pm.topology) + ") 参考 GND 覆盖率 " +
            ((pm.ic_gnd_coverage_pct ?? pm.ref_gnd_coverage_pct) == null ? "未测量" : (pm.ic_gnd_coverage_pct ?? pm.ref_gnd_coverage_pct) + "%"),
          x_mil: ctr ? ctr[0] : null,
          y_mil: ctr ? ctr[1] : null,
          label: "M5 电源模块 " + pm.designator,
        });
      });
      (gnd.split_crossings || []).slice(0, 5).forEach((sc) => {
        detailLines.push({
          text: "[M5 跨缝] " + sc.net + " L" + sc.layerId + " 跨越 L" + sc.ref_layerId + " " + sc.gap_mm + "mm 缝隙 (" + sc.x_mil + ", " + sc.y_mil + " mil)",
          x_mil: sc.x_mil,
          y_mil: sc.y_mil,
          label: "M5 跨缝 " + sc.net,
        });
      });
      (gnd.domain_mixing || []).slice(0, 4).forEach((dm) => {
        detailLines.push({
          text: "[M5 混排] " + (dm.detail || (dm.analog_item + " 距 " + dm.power_item + " " + dm.distance_mm + "mm")),
          x_mil: dm.x_mil,
          y_mil: dm.y_mil,
          label: "M5 混排 " + (dm.analog_item || ""),
        });
      });
      (gnd.warnings || []).forEach((w) => detailLines.push("[M5 提示] " + w));
      const det = detailsList("展开问题明细（" + detailLines.length + " 条 · 带坐标项可点击定位画布）", detailLines, actions);
      if (det) card.appendChild(det);

      // Extra v0.9 utility actions directly from audit card
      const utilBar = el("div", "card-actions");
      const rptBtn = el("button", "btn-secondary-sm", "生成 SVG/HTML 红线报告");
      rptBtn.type = "button";
      rptBtn.addEventListener("click", () => actions.quickRun("report", true));
      utilBar.appendChild(rptBtn);
      if (schStats) {
        const pinBtn = el("button", "btn-secondary-sm", "预览排针功能标脚");
        pinBtn.type = "button";
        pinBtn.addEventListener("click", () => actions.quickRun("pin-labels", true));
        utilBar.appendChild(pinBtn);
      }
      card.appendChild(utilBar);

      // Smart Next-Step Recommendations
      const recs = Array.isArray(b.recommendations) && b.recommendations.length
        ? b.recommendations
        : deriveRecommendations(b);
      if (recs.length) {
        const recBox = el("div", "rec-box");
        recBox.appendChild(el("div", "rec-title", "推荐下一步操作"));
        const autoActions = [];
        recs.forEach((rec) => {
          const item = el("div", "rec-item");
          const hd = el("div", "rec-head");
          const left = el("div", "rec-head-left");
          const isAuto = rec.mode === "auto";
          left.appendChild(badge(isAuto ? "可自动修复" : "整改建议", isAuto ? "accent" : "warn"));
          left.appendChild(el("span", "", rec.title || ""));
          hd.appendChild(left);
          if (rec.priority === "P0") hd.appendChild(badge("优先", "err"));
          item.appendChild(hd);
          if (rec.reason) item.appendChild(el("div", "rec-reason", rec.reason));

          if (rec.action && rec.action.button_label) {
            const ft = el("div", "rec-footer");
            const btn = el("button", isAuto ? "btn-primary-sm" : "btn-secondary-sm", rec.action.button_label);
            btn.type = "button";
            btn.addEventListener("click", () => actions.runRecommendation(rec.action));
            ft.appendChild(btn);
            item.appendChild(ft);
            if (isAuto && rec.action.kind === "run" && rec.action.command !== "validate") {
              autoActions.push(rec.action);
            }
          }
          recBox.appendChild(item);
        });
        if (autoActions.length >= 2) {
          const allBtn = el("button", "rec-all-btn", "一键顺序预览全部自动修复（" + autoActions.length + " 项）");
          allBtn.type = "button";
          allBtn.addEventListener("click", () => actions.runSequence(autoActions));
          recBox.appendChild(allBtn);
        }
        card.appendChild(recBox);
      }
      wrap.appendChild(card);
    });
    wrap.appendChild(rawJsonDetails(res));
    return wrap;
  }

  function renderWriteBackStatus(wb) {
    if (!wb) return null;
    const row = el("div", "metric-row");
    const ok = wb.format_ok !== false && !wb.rolled_back;
    const label = wb.rolled_back
      ? "格式校验未通过，已自动回滚"
      : wb.changed
        ? "已安全写回工程文件"
        : "无需修改工程文件";
    const sub = wb.changed
      ? "更新 " + (wb.updated_count || 0) + " · 新增 " + (wb.added_count || 0) + " · 删除 " + (wb.deleted_count || 0)
      : "";
    const left = el("div", "metric-name");
    left.appendChild(el("span", "", label));
    if (sub) left.appendChild(el("span", "metric-sub", sub));
    row.appendChild(left);
    row.appendChild(badge(wb.validated ? (wb.format_ok ? "格式校验通过" : "校验未通过") : "未校验", ok ? "ok" : "err"));
    return row;
  }

  function renderWriteBackAlerts(wb, command, res) {
    const wbSessions = wb && Array.isArray(wb.active_eda_sessions) ? wb.active_eda_sessions : [];
    const resSessions = res && Array.isArray(res.active_eda_sessions) ? res.active_eda_sessions : [];
    const sessions = wbSessions.length ? wbSessions : resSessions;
    const rawWarnings = []
      .concat(wb && Array.isArray(wb.warnings) ? wb.warnings : [])
      .concat(res && Array.isArray(res.writeback_warnings) ? res.writeback_warnings : []);

    const warnings = [];
    rawWarnings.forEach((w) => {
      const text = String(w || "").trim();
      if (text && !warnings.includes(text)) warnings.push(text);
    });

    if (sessions.length && !warnings.some((w) => w.indexOf("Ctrl+S") !== -1)) {
      warnings.unshift(
        "检测到目标工程正在嘉立创 EDA 中打开：请勿在 EDA 窗口直接按 Ctrl+S（以免内存旧状态覆盖磁盘写回结果），请关闭当前工程后重新打开以加载最新磁盘修改。"
      );
    }
    const needPour = Boolean(
      (wb && wb.rebuild_pour_recommended) || (command === "chamfer" && wb && wb.changed)
    );
    if (needPour && !warnings.some((w) => w.indexOf("重建铺铜") !== -1)) {
      warnings.push(
        "本次写回修改了铜皮走线（M2 45° 倒角）：在嘉立创 EDA 重新打开工程后，请执行「重建铺铜」（Shift+B）以更新铺铜避让与间距。"
      );
    }

    if (!warnings.length && !sessions.length) return null;

    const isOpen = sessions.length > 0;
    const box = el("div", "wb-alert-box" + (isOpen ? " is-open-session" : ""));
    box.setAttribute("role", "alert");

    const head = el("div", "wb-alert-head");
    head.appendChild(
      el("span", "", isOpen ? "⚠ 写回防覆盖提醒 · 工程正在 EDA 中打开" : "⚠ 写回后操作提醒")
    );
    head.appendChild(badge(isOpen ? "请勿 Ctrl+S" : "建议重建铺铜", isOpen ? "err" : "warn"));
    box.appendChild(head);

    warnings.forEach((line) => {
      box.appendChild(el("div", "wb-alert-item", "• " + line));
    });
    return box;
  }

  function renderConfirmBar(meta, actions, res) {
    const bar = el("div", "confirm-bar");
    const info = el("div", "confirm-info", "预览模式 · 尚未修改工程文件");
    info.appendChild(el("small", "", "确认后将自动备份原工程并执行官方格式校验，异常自动回滚"));
    const activeSessions = res && Array.isArray(res.active_eda_sessions) ? res.active_eda_sessions : [];
    if (activeSessions.length) {
      info.appendChild(
        el(
          "span",
          "confirm-warn",
          "⚠ 检测到该工程正在嘉立创 EDA 中打开：写回后请勿在 EDA 中按 Ctrl+S，需关闭后重新打开工程！"
        )
      );
    }
    if (meta && meta.command === "chamfer") {
      info.appendChild(el("small", "", "提示：M2 45° 倒角写回后，请在 EDA 中执行「重建铺铜」（Shift+B）。"));
    }
    if (actions && typeof actions.switchToLiveCanvas === "function" && actions.inEda) {
      const hintRow = el("div", "live-switch-hint");
      hintRow.appendChild(el("span", "", "当前为本地磁盘文件模式（不会直接修改右侧画布）。"));
      const swBtn = el("button", "live-switch-btn", "⚡ 切回「当前画布（实时直连）」");
      swBtn.type = "button";
      swBtn.addEventListener("click", () => actions.switchToLiveCanvas());
      hintRow.appendChild(swBtn);
      info.appendChild(hintRow);
    }
    const btns = el("div", "confirm-btns");
    const okBtn = el("button", "btn-primary-sm", "确认写回");
    okBtn.type = "button";
    const cancelBtn = el("button", "btn-secondary-sm", "取消");
    cancelBtn.type = "button";

    okBtn.addEventListener("click", async () => {
      okBtn.disabled = true;
      cancelBtn.disabled = true;
      okBtn.textContent = "写回中...";
      const done = await actions.confirmWrite(meta);
      if (done) {
        bar.replaceWith(badge("已触发确认写回，请查看下方结果", "ok"));
      } else {
        okBtn.disabled = false;
        cancelBtn.disabled = false;
        okBtn.textContent = "重试写回";
      }
    });
    cancelBtn.addEventListener("click", () => {
      bar.replaceWith(badge("已取消写回", ""));
    });

    btns.appendChild(okBtn);
    btns.appendChild(cancelBtn);
    bar.appendChild(info);
    bar.appendChild(btns);
    return bar;
  }

  function renderLiveApplyBar(meta, board, actions) {
    const ops = (board && board.canvas_ops) || {};
    const bar = el("div", "confirm-bar is-live");
    const info = el("div", "confirm-info", "画布直连预览 · 尚未修改当前画布");
    info.appendChild(
      el("small", "", "点击后将通过原子命令组实时修改当前打开的 PCB 画布（支持 Ctrl+Z 一键撤销，异常自动回滚）")
    );
    let rebuildCb = null;
    if (ops.rebuild_pours) {
      const optRow = el("label", "live-pour-opt");
      rebuildCb = document.createElement("input");
      rebuildCb.type = "checkbox";
      rebuildCb.checked = true;
      optRow.appendChild(rebuildCb);
      optRow.appendChild(
        document.createTextNode("应用后自动重建铺铜（rebuildAllCopperRegions，含在本次 Ctrl+Z 撤销组内）")
      );
      info.appendChild(optRow);
    }

    const btns = el("div", "confirm-btns");
    const okBtn = el("button", "btn-primary-sm", "应用到当前画布（支持 Ctrl+Z 撤销）");
    okBtn.type = "button";
    const cancelBtn = el("button", "btn-secondary-sm", "取消");
    cancelBtn.type = "button";

    okBtn.addEventListener("click", async () => {
      okBtn.disabled = true;
      cancelBtn.disabled = true;
      okBtn.textContent = "正在实时应用到画布...";
      const rebuildPours = rebuildCb ? Boolean(rebuildCb.checked) : Boolean(ops.rebuild_pours);
      const done = actions.applyLiveCanvas
        ? await actions.applyLiveCanvas(meta, board, { rebuildPours })
        : false;
      if (done) {
        bar.replaceWith(badge("已实时应用到当前画布（支持 Ctrl+Z 一键撤销）", "ok"));
      } else if (meta && (meta.live_apply_blocked || meta.live_apply_state === "STATE_UNKNOWN")) {
        // R2-02: a frozen board must not offer "重试应用到当前画布" —
        // the retry entry stays disabled until reconciliation clears it.
        okBtn.disabled = true;
        cancelBtn.disabled = false;
        okBtn.textContent = "已冻结：请先对账";
      } else {
        okBtn.disabled = false;
        cancelBtn.disabled = false;
        okBtn.textContent = "重试应用到当前画布";
      }
    });
    cancelBtn.addEventListener("click", () => {
      meta.pending_live_apply = false;
      bar.replaceWith(badge("已取消应用到画布", ""));
    });

    // R2-16: reconcile entry point, rendered whenever the Studio action
    // exists. It re-captures a snapshot and compares it read-only.
    if (actions && typeof actions.reconcileLiveUnknown === "function") {
      const recBtn = el("button", "btn-secondary-sm", "重新抓取快照对账");
      recBtn.type = "button";
      recBtn.addEventListener("click", async () => {
        recBtn.disabled = true;
        recBtn.textContent = "正在抓取快照对账...";
        try {
          await actions.reconcileLiveUnknown(meta, board);
        } finally {
          recBtn.disabled = false;
          recBtn.textContent = "重新抓取快照对账";
        }
      });
      btns.appendChild(recBtn);
    }

    btns.appendChild(okBtn);
    btns.appendChild(cancelBtn);
    bar.appendChild(info);
    bar.appendChild(btns);
    return bar;
  }

  function renderLiveAppliedBanner(liveRes, meta, actions) {
    const wrap = el("div", "live-applied-banner");
    const head = el("div", "live-applied-head");
    const unverified = meta && meta.live_apply_state === "APPLIED_UNVERIFIED";
    // R2-09/R2-10: APPLIED_VERIFIED is geometry-only — when pours were
    // requested, say the pours are unverified instead of a plain "已实时应用".
    const poursUnverified =
      liveRes && liveRes.state === "APPLIED_VERIFIED" && liveRes.poursVerified === false;
    head.appendChild(
      el(
        "span",
        "",
        unverified
          ? "⚠ 已提交但未验证"
          : poursUnverified
            ? "✓ 已实时应用到当前画布（铺铜未验证，仅几何已验证）"
            : "✓ 已实时应用到当前画布"
      )
    );
    head.appendChild(badge(unverified ? "未能抓取应用后快照" : "支持 Ctrl+Z 撤销", unverified ? "warn" : "ok"));
    wrap.appendChild(head);

    const c = (liveRes && liveRes.counts) || {};
    const parts = [];
    if (c.modified_attributes) parts.push("挪动位号 " + c.modified_attributes);
    if (c.created_strings) parts.push("创建丝印 " + c.created_strings);
    if (c.modified_lines) parts.push("更新走线 " + c.modified_lines);
    if (c.created_lines) parts.push("新增倒角段 " + c.created_lines);
    if (liveRes && liveRes.poursRebuilt) parts.push(poursUnverified ? "已自动重建铺铜（铺铜未验证）" : "已自动重建铺铜");
    if (c.fallback_matched) parts.push("兜底匹配 " + c.fallback_matched);
    wrap.appendChild(
      el("div", "live-applied-sub", (parts.join(" · ") || "画布已更新") + " · 无需关闭重开工程")
    );

    const nextBar = el("div", "card-actions");
    if (meta && meta.live_before_snapshot_id && meta.live_after_snapshot_id && actions.compareLiveReport) {
      const cmpBtn = el("button", "btn-primary-sm", "生成前后对比红线报告");
      cmpBtn.type = "button";
      cmpBtn.addEventListener("click", () =>
        actions.compareLiveReport(meta.live_before_snapshot_id, meta.live_after_snapshot_id)
      );
      nextBar.appendChild(cmpBtn);
    }
    const reAudit = el("button", "btn-secondary-sm", "重新体检复验当前画布");
    reAudit.type = "button";
    reAudit.addEventListener("click", () => actions.quickRun("audit"));
    nextBar.appendChild(reAudit);
    wrap.appendChild(nextBar);
    return wrap;
  }

  function appendPostWriteActions(card, writeback, actions) {
    const nextBar = el("div", "card-actions");
    const reAudit = el("button", "btn-secondary-sm", "重新一键体检复验");
    reAudit.type = "button";
    reAudit.addEventListener("click", () => actions.quickRun("audit"));
    nextBar.appendChild(reAudit);

    if (writeback && writeback.snapshot_path && actions.compareReport) {
      const cmpBtn = el("button", "btn-primary-sm", "生成前后对比红线报告");
      cmpBtn.type = "button";
      cmpBtn.addEventListener("click", () => actions.compareReport(writeback.snapshot_path));
      nextBar.appendChild(cmpBtn);
    }

    const valBtn = el("button", "btn-secondary-sm", "执行格式校验");
    valBtn.type = "button";
    valBtn.addEventListener("click", () => actions.quickRun("validate"));
    nextBar.appendChild(valBtn);
    card.appendChild(nextBar);
  }

  function renderSilkscreen(res, meta, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    (res.boards || []).forEach((b) => {
      const s = b.summary || {};
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", "丝印全局自动排版 (M1)"));
      const stateBadgeText = liveStateBadgeText(meta, res);
      const stateBadgeTone = liveStateBadgeTone(meta, res);
      head.appendChild(badge(stateBadgeText, stateBadgeTone));
      card.appendChild(head);

      const list = el("div", "metric-list");
      const bf = b.before || {};
      const af = b.after || {};
      const confSub =
        "下降 " + (s.conflict_reduction_pct ?? 0) + "%"
        + "（焊盘 " + (bf.pad_overlap_count ?? 0) + "→" + (af.pad_overlap_count ?? 0)
        + " · 互叠 " + (bf.silk_overlap_count ?? 0) + "→" + (af.silk_overlap_count ?? 0)
        + " · 出板框 " + (bf.out_of_board_count ?? 0) + "→" + (af.out_of_board_count ?? 0) + "）";
      list.appendChild(
        metricRow(
          "空间冲突",
          confSub,
          (s.before_conflicts ?? 0) + " → " + (s.after_conflicts ?? 0),
          (s.after_conflicts ?? 0) === 0 ? "ok" : "warn"
        )
      );
      list.appendChild(
        metricRow(
          "全部问题",
          "含倒字朝向与字高规范",
          (s.before_issues ?? 0) + " → " + (s.after_issues ?? 0),
          (s.after_issues ?? 0) === 0 ? "ok" : "warn"
        )
      );
      if (s.after_unified_orientation_pct !== undefined && s.after_avg_dist_to_comp_mil !== undefined) {
        const prefAng = Math.round(Number(s.preferred_angle_deg ?? 0));
        list.appendChild(
          metricRow(
            "排版质量",
            "朝向统一（" + prefAng + "°）："
              + (s.before_unified_orientation_pct ?? 100) + "% → " + s.after_unified_orientation_pct + "%",
            "均距 " + s.after_avg_dist_to_comp_mil + " mil · 最大 " + (s.after_max_dist_to_comp_mil ?? 0) + " mil",
            (s.after_unified_orientation_pct ?? 0) >= 95 ? "ok" : "accent"
          )
        );
      }
      list.appendChild(
        metricRow(
          "调整统计",
          "保持不变 " + (s.unchanged_count ?? 0) + " 个",
          "挪动 " + (s.applied_count ?? 0) + " · 跳过 " + (s.skipped_count ?? 0),
          "accent"
        )
      );
      const wbRow = renderWriteBackStatus(b.writeback);
      if (wbRow) list.appendChild(wbRow);
      card.appendChild(list);

      if (b.writeback && b.writeback.snapshot_path) {
        card.appendChild(el("div", "metric-sub", "备份文件：" + b.writeback.snapshot_path));
      }
      const silkAlert = !meta.live_mode ? renderWriteBackAlerts(b.writeback, "silkscreen", res) : null;
      if (silkAlert && !res.dry_run) card.appendChild(silkAlert);
      const lines = (b.applied || []).slice(0, 14).map((a) => {
        const bf = a.from || {};
        const af = a.to || {};
        const rs = (a.reasons || []).map((r) => SILK_REASON_LABELS[r] || r).join("/");
        return {
          text: a.designator + (rs ? " [" + rs + "]" : "")
            + "：距器件 " + (a.dist_to_comp_mil ?? 0) + " mil，挪动 " + (a.displacement_mil ?? 0) + " mil，角度 " + (bf.angle_deg ?? 0) + "° → " + (af.angle_deg ?? 0) + "°",
          x_mil: af.x_mil ?? bf.x_mil,
          y_mil: af.y_mil ?? bf.y_mil,
          label: "M1 丝印 " + a.designator,
        };
      });
      const det = detailsList("挪动明细（展示前 " + lines.length + " / 共 " + (b.applied || []).length + " 项）", lines, actions);
      if (det) card.appendChild(det);

      if (meta.live_mode) {
        if (meta.live_applied) {
          card.appendChild(renderLiveAppliedBanner(meta.live_apply_result, meta, actions));
        } else if (meta.pending_live_apply && (s.applied_count || 0) > 0) {
          card.appendChild(renderLiveApplyBar(meta, b, actions));
        }
      } else if (meta.pending_write && (s.applied_count || 0) > 0) {
        card.appendChild(renderConfirmBar(meta, actions, res));
      } else if (!res.dry_run) {
        appendPostWriteActions(card, b.writeback, actions);
      }
      wrap.appendChild(card);
    });
    wrap.appendChild(rawJsonDetails(res));
    return wrap;
  }

  function renderPinLabels(res, meta, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    (res.boards || []).forEach((b) => {
      const s = b.summary || {};
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", "排针/接口功能丝印标脚 (M1)"));
      const hr = el("div", "card-head-right");
      hr.appendChild(badge("语义: " + (b.semantic_source || res.vendor || "rules"), "accent"));
      const pinStateText = liveStateBadgeText(meta, res);
      const pinStateTone = liveStateBadgeTone(meta, res);
      hr.appendChild(badge(pinStateText, pinStateTone));
      head.appendChild(hr);
      card.appendChild(head);

      const list = el("div", "metric-list");
      list.appendChild(
        metricRow(
          "识别排针/接口",
          res.has_schematic ? "已结合 .esch2 原理图与对端器件引脚语义" : "未找到原理图，使用 PCB 网络名提炼",
          (s.header_count ?? 0) + " 组",
          (s.header_count || 0) > 0 ? "accent" : "warn"
        )
      );
      const placedCnt = s.placed_count ?? 0;
      const totPins = s.total_target_pins ?? 0;
      const skipTxt = formatCounts(s.skip_reasons, PIN_SKIP_LABELS);
      list.appendChild(
        metricRow(
          "功能丝印选位",
          skipTxt ? "跳过原因：" + skipTxt : "全部通过 SilkscreenObstacleMap 避让预检",
          placedCnt + " / " + totPins + " (" + (s.placement_rate_pct ?? 0) + "%)",
          placedCnt > 0 && (s.skipped_count || 0) === 0 ? "ok" : placedCnt > 0 ? "accent" : "warn"
        )
      );
      const wbRow = renderWriteBackStatus(b.writeback);
      if (wbRow) list.appendChild(wbRow);
      card.appendChild(list);

      if (b.writeback && b.writeback.snapshot_path) {
        card.appendChild(el("div", "metric-sub", "备份文件：" + b.writeback.snapshot_path));
      }
      const pinAlert = !meta.live_mode ? renderWriteBackAlerts(b.writeback, "pin-labels", res) : null;
      if (pinAlert && !res.dry_run) card.appendChild(pinAlert);
      const placedLines = (b.placed || []).slice(0, 20).map((p) => ({
        text: p.designator + "." + p.pin_number + " (" + (p.net_name || "?") + ") → " + p.label + "  [" + p.x_mil + ", " + p.y_mil + " mil · " + p.angle_deg + "°]",
        x_mil: p.x_mil,
        y_mil: p.y_mil,
        label: "M1 标脚 " + p.designator + "." + p.pin_number,
      }));
      const det = detailsList("标脚清单（展示 " + placedLines.length + " / 共 " + (b.placed || []).length + " 脚）", placedLines, actions);
      if (det) card.appendChild(det);

      const skipLines = (b.skipped || []).slice(0, 12).map((sk) => {
        return "[" + (PIN_SKIP_LABELS[sk.reason_code] || sk.reason_code) + "] " + sk.designator + "." + sk.pin_number + "：" + (sk.detail || "");
      });
      const skipDet = detailsList("跳过明细（" + (b.skipped || []).length + " 脚）", skipLines);
      if (skipDet) card.appendChild(skipDet);

      if (meta.live_mode) {
        if (meta.live_applied) {
          card.appendChild(renderLiveAppliedBanner(meta.live_apply_result, meta, actions));
        } else if (meta.pending_live_apply && placedCnt > 0) {
          card.appendChild(renderLiveApplyBar(meta, b, actions));
        }
      } else if (meta.pending_write && placedCnt > 0) {
        card.appendChild(renderConfirmBar(meta, actions, res));
      } else if (!res.dry_run) {
        appendPostWriteActions(card, b.writeback, actions);
      }
      wrap.appendChild(card);
    });
    wrap.appendChild(rawJsonDetails(res));
    return wrap;
  }

  function renderChamfer(res, meta, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    (res.boards || []).forEach((b) => {
      const bf = b.before || {};
      const af = b.after || {};
      const s = b.summary || {};
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", "安全 45° 自动倒角 (M2)"));
      const chStateText = liveStateBadgeText(meta, res);
      const chStateTone = liveStateBadgeTone(meta, res);
      head.appendChild(badge(chStateText, chStateTone));
      card.appendChild(head);

      const list = el("div", "metric-list");
      list.appendChild(
        metricRow("直角/锐角拐点", "直角 " + (bf.right_angle_count ?? 0) + " → " + (af.right_angle_count ?? 0), (bf.total ?? 0) + " → " + (af.total ?? 0), "accent")
      );
      const skipText = formatCounts(s.skip_reasons, CHAMFER_SKIP_LABELS);
      list.appendChild(metricRow("处理统计", skipText || "已完成碰撞安全预检", "倒角 " + (s.applied_count ?? 0) + " · 跳过 " + (s.skipped_count ?? 0), (s.applied_count || 0) > 0 ? "ok" : "warn"));
      const wbRow = renderWriteBackStatus(b.writeback);
      if (wbRow) list.appendChild(wbRow);
      card.appendChild(list);

      if ((s.applied_count || 0) === 0 && (s.skipped_count || 0) > 0) {
        card.appendChild(el("div", "metric-sub", "说明：板面走线已较规整，当前检出项属于多分支分叉节点或狭窄冲突区，为防断网/短路已安全跳过。"));
      }
      if (b.writeback && b.writeback.snapshot_path) {
        card.appendChild(el("div", "metric-sub", "备份文件：" + b.writeback.snapshot_path));
      }
      const chamferAlert = !meta.live_mode ? renderWriteBackAlerts(b.writeback, "chamfer", res) : null;
      if (chamferAlert && !res.dry_run) card.appendChild(chamferAlert);
      const lines = (b.applied || []).slice(0, 12).map((a) => {
        const pt = Array.isArray(a.corner_mil) ? a.corner_mil[0] + ", " + a.corner_mil[1] : "";
        return {
          text: (a.net || "走线") + "（层 " + a.layerId + "）坐标 (" + pt + ") 切边 " + (a.chamfer_setback_mil ?? 0) + " mil",
          x_mil: Array.isArray(a.corner_mil) ? a.corner_mil[0] : null,
          y_mil: Array.isArray(a.corner_mil) ? a.corner_mil[1] : null,
          label: "M2 倒角 " + (a.net || ""),
        };
      });
      const det = detailsList("倒角明细（展示前 " + lines.length + " / 共 " + (b.applied || []).length + " 处）", lines, actions);
      if (det) card.appendChild(det);

      const skipLines = (b.skipped || []).slice(0, 12).map((sk) => {
        const pt = Array.isArray(sk.corner_mil) ? sk.corner_mil[0] + ", " + sk.corner_mil[1] : "";
        const label = CHAMFER_SKIP_LABELS[sk.reason_code] || sk.reason_code;
        return {
          text: "[" + label + "] " + (sk.net || "走线") + "（层 " + sk.layerId + "，" + pt + "）：" + (sk.detail || ""),
          x_mil: Array.isArray(sk.corner_mil) ? sk.corner_mil[0] : null,
          y_mil: Array.isArray(sk.corner_mil) ? sk.corner_mil[1] : null,
          label: "M2 跳过 " + (sk.net || ""),
        };
      });
      const skipDet = detailsList("跳过原因明细（展示前 " + skipLines.length + " / 共 " + (b.skipped || []).length + " 处）", skipLines, actions);
      if (skipDet) card.appendChild(skipDet);

      if (meta.live_mode) {
        if (meta.live_applied) {
          card.appendChild(renderLiveAppliedBanner(meta.live_apply_result, meta, actions));
        } else if (meta.pending_live_apply && (s.applied_count || 0) > 0) {
          card.appendChild(renderLiveApplyBar(meta, b, actions));
        }
      } else if (meta.pending_write && (s.applied_count || 0) > 0) {
        card.appendChild(renderConfirmBar(meta, actions, res));
      } else if (!res.dry_run) {
        appendPostWriteActions(card, b.writeback, actions);
      }
      wrap.appendChild(card);
    });
    wrap.appendChild(rawJsonDetails(res));
    return wrap;
  }

  function renderReport(res, actions) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", "交互式 SVG/HTML 红线诊断报告 · " + (res.board_title || res.project || "")));
    head.appendChild(badge(res.compare_mode ? "前后对比" : "单板红线", "accent"));
    card.appendChild(head);

    const bm = res.before_metrics || {};
    const am = res.after_metrics || null;
    const list = el("div", "metric-list");
    const fmtVal = (k) => (am ? (bm[k] ?? 0) + " → " + (am[k] ?? 0) : String(bm[k] ?? 0));

    list.appendChild(metricRow("丝印冲突 (M1)", "焊盘 / 互叠 / 出板框", fmtVal("silk_conflicts"), (am ? am.silk_conflicts : bm.silk_conflicts) === 0 ? "ok" : "warn"));
    list.appendChild(metricRow("直角/锐角 (M2)", "可倒角拐点 " + (am ? am.angles_chamferable : (bm.angles_chamferable ?? 0)) + " 处", fmtVal("angles_total"), "accent"));
    list.appendChild(metricRow("去耦与差分 (M3/M4)", "差分对 " + (bm.diff_pairs ?? 0) + " 组（超差 " + (bm.diff_warns ?? 0) + "）", "去耦 " + fmtVal("decouple_issues"), (bm.decouple_issues || 0) === 0 ? "ok" : "warn"));
    list.appendChild(metricRow("电源与地回流 (M5)", "电源模块 " + (bm.m5_power_modules ?? 0) + " · 跨缝 " + (bm.m5_split_crossings ?? 0) + " · 混排 " + (bm.m5_domain_mixing ?? 0), fmtVal("m5_issues") + " 项", (bm.m5_errors || 0) > 0 ? "err" : "accent"));
    card.appendChild(list);

    const sizeKb = res.html_bytes ? (res.html_bytes / 1024).toFixed(1) + " KB" : "";
    card.appendChild(el("div", "metric-sub", "离线单文件报告（零 CDN，支持图层开关与缩放）：" + (res.out || "") + (sizeKb ? " (" + sizeKb + ")" : "")));

    const actBar = el("div", "card-actions");
    const openBtn = el("button", "btn-primary-sm", "在浏览器打开交互报告");
    openBtn.type = "button";
    openBtn.addEventListener("click", () => actions.openReport(res));
    actBar.appendChild(openBtn);

    const copyBtn = el("button", "btn-secondary-sm", "复制报告路径");
    copyBtn.type = "button";
    copyBtn.addEventListener("click", () => {
      if (navigator.clipboard && navigator.clipboard.writeText && res.out) {
        navigator.clipboard.writeText(res.out);
        copyBtn.textContent = "已复制路径";
        setTimeout(() => { copyBtn.textContent = "复制报告路径"; }, 1400);
      }
    });
    actBar.appendChild(copyBtn);
    card.appendChild(actBar);
    card.appendChild(rawJsonDetails(res));
    return card;
  }

  function renderEvalModels(res, actions) {
    const log = res.log || {};
    const s = log.summary || {};
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", "T6 多厂商大模型横向兼容评测矩阵"));
    const hr = el("div", "card-head-right");
    hr.appendChild(badge(res.cached ? "已存基准" : "实时实测", res.cached ? "accent" : "ok"));
    hr.appendChild(badge("实测 " + (s.tested_vendors ?? 0) + " / " + (s.total_vendors ?? 12) + " 家", "ok"));
    head.appendChild(hr);
    card.appendChild(head);

    const git = log.git || {};
    const stats = el("div", "stats-row");
    stats.appendChild(el("span", "", "PASS " + (s.passed_vendors ?? 0)));
    stats.appendChild(el("span", "", "· PARTIAL " + (s.partial_vendors ?? 0)));
    stats.appendChild(el("span", "", "· 待配 " + (s.skipped_vendors ?? 0)));
    if (git.commit_short) stats.appendChild(el("span", "", "· 基线 " + git.commit_short));
    if (log.generated_at_utc) stats.appendChild(el("span", "", "· " + log.generated_at_utc));
    card.appendChild(stats);

    const tableWrap = el("div", "t6-table-wrap");
    const table = el("table", "t6-table");
    const thead = document.createElement("thead");
    const hrRow = document.createElement("tr");
    ["厂商", "模型", "状态", "通过", "Schema", "命中率", "防幻觉", "平均耗时"].forEach((col) => {
      hrRow.appendChild(el("th", "", col));
    });
    thead.appendChild(hrRow);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    (log.vendors || []).forEach((v) => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", "", v.vendor));
      tr.appendChild(el("td", "", v.model));
      const stCell = document.createElement("td");
      const [stText, stTone] = EVAL_STATUS_LABELS[v.status] || [v.status, ""];
      stCell.appendChild(badge(stText, stTone));
      tr.appendChild(stCell);

      const skipped = String(v.status || "").startsWith("SKIPPED");
      tr.appendChild(el("td", "", skipped ? "—/" + (v.tasks_total || 8) : (v.tasks_passed + "/" + v.tasks_total)));
      tr.appendChild(el("td", "", skipped ? "—" : Math.round((v.schema_pass_rate || 0) * 100) + "%"));
      tr.appendChild(el("td", "", skipped ? "—" : ((v.avg_key_hit_rate || 0) * 100).toFixed(1) + "%"));
      tr.appendChild(el("td", "", skipped ? "—" : Math.round((v.anti_hallucination_rate || 0) * 100) + "%"));
      tr.appendChild(el("td", "", skipped ? (v.pending_env || "—") : (v.avg_latency_ms + " ms")));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    tableWrap.appendChild(table);
    card.appendChild(tableWrap);

    const actBar = el("div", "card-actions");
    const runAllBtn = el("button", "btn-primary-sm", "复跑全部已配置厂商实测");
    runAllBtn.type = "button";
    runAllBtn.addEventListener("click", () => actions.runEvalModels(null));
    actBar.appendChild(runAllBtn);

    const runGemBtn = el("button", "btn-secondary-sm", "单测 Google-Gemini");
    runGemBtn.type = "button";
    runGemBtn.addEventListener("click", () => actions.runEvalModels(["Google-Gemini"]));
    actBar.appendChild(runGemBtn);
    card.appendChild(actBar);
    card.appendChild(rawJsonDetails(res));
    return card;
  }

  function renderValidate(res) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", "工程格式校验 · " + (res.project || "")));
    head.appendChild(badge(res.all_ok ? "全部通过" : "存在问题", res.all_ok ? "ok" : "err"));
    card.appendChild(head);
    const list = el("div", "metric-list");
    (res.files || []).forEach((f) => {
      const name = String(f.file || "").split(/[\\/]/).pop();
      const sum = f.summary && typeof f.summary === "object"
        ? "错误 " + (f.summary.errors ?? 0) + " · 警告 " + (f.summary.warnings ?? 0)
        : String(f.summary || "");
      list.appendChild(metricRow(name, sum, f.format_ok ? "通过" : "未通过", f.format_ok ? "ok" : "err"));
    });
    card.appendChild(list);
    card.appendChild(rawJsonDetails(res));
    return card;
  }

  function renderDoctor(res, actions) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", "嘉立创 EDA 连接诊断"));
    const connected = Boolean(res.ok && res.doctor && res.doctor.connected);
    head.appendChild(badge(connected ? "已连接" : "未连接", connected ? "ok" : "err"));
    card.appendChild(head);
    const list = el("div", "metric-list");
    if (res.doctor && res.doctor.bridgeVersion) {
      list.appendChild(metricRow("客户端版本", "", res.doctor.bridgeVersion, "ok"));
    }
    if (res.mode && res.mode.mode) {
      const modeText = EDA_MODE_LABELS[String(res.mode.mode).toUpperCase()] || res.mode.mode;
      list.appendChild(metricRow("运行模式", "", modeText, "accent"));
    }
    const alive = Array.isArray(res.sessions) ? res.sessions.filter((s) => s && s.status === "alive") : [];
    list.appendChild(metricRow("活动窗口", "", alive.length + " 个", alive.length ? "ok" : "warn"));
    alive.forEach((s) => {
      if (s.path) {
        const row = metricRow(s.title || "当前工程", s.path, "选用", "accent");
        row.classList.add("clickable-row");
        row.addEventListener("click", () => actions.selectProjectPath(s.path));
        list.appendChild(row);
      }
    });
    card.appendChild(list);
    card.appendChild(rawJsonDetails(res));
    return card;
  }

  function renderProjects(res, actions) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", "可用工程列表"));
    head.appendChild(badge((res.projects || []).length + " 个", ""));
    card.appendChild(head);
    const list = el("div", "metric-list");
    (res.projects || []).forEach((p) => {
      const srcLabel = PROJECT_SOURCE_LABELS[p.source] || p.source;
      const row = metricRow(p.name, srcLabel, "切换", "accent");
      row.title = p.path;
      row.classList.add("clickable-row");
      row.addEventListener("click", () => actions.selectProject(p));
      list.appendChild(row);
    });
    card.appendChild(list);
    return card;
  }

  function renderAdvise(res, actions) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.appendChild(el("span", "", (res.title || "整改方案") + (res.focus ? " (" + res.focus + ")" : "")));
    head.appendChild(badge(res.source === "rules" ? "工程清单" : res.source, "accent"));
    card.appendChild(head);

    const list = el("div", "advice-list");
    (res.steps || []).forEach((step, idx) => {
      list.appendChild(el("div", "advice-step", (idx + 1) + ". " + step));
    });
    card.appendChild(list);

    const actBar = el("div", "card-actions");
    ["M2", "M3", "M4", "M5"].forEach((mod) => {
      if (mod !== res.focus && actions.adviseFocus) {
        const btn = el("button", "btn-secondary-sm", "查看 " + mod + " 建议");
        btn.type = "button";
        btn.addEventListener("click", () => actions.adviseFocus(mod));
        actBar.appendChild(btn);
      }
    });
    const reAudit = el("button", "btn-secondary-sm", "改完后重新体检");
    reAudit.type = "button";
    reAudit.addEventListener("click", () => actions.quickRun("audit"));
    actBar.appendChild(reAudit);
    card.appendChild(actBar);
    return card;
  }

  global.LPRenderers = {
    PROJECT_SOURCE_LABELS,
    renderResult(command, result, meta, actions) {
      if (!result) return null;
      if (command === "audit") return renderAudit(result, meta, actions);
      if (command === "silkscreen") return renderSilkscreen(result, meta, actions);
      if (command === "pin-labels") return renderPinLabels(result, meta, actions);
      if (command === "chamfer") return renderChamfer(result, meta, actions);
      if (command === "report") return renderReport(result, actions);
      if (command === "eval-models") return renderEvalModels(result, actions);
      if (command === "validate") return renderValidate(result);
      if (command === "doctor") return renderDoctor(result, actions);
      if (command === "projects") return renderProjects(result, actions);
      if (command === "advise") return renderAdvise(result, actions);
      return null;
    },
  };
})(window);
