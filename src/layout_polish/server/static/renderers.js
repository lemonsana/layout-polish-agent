/* Structured result card renderers (DOM-only, plain Chinese labels). */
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
    VIA_OVERLAP: "压过孔",
    SILK_OVERLAP: "丝印互叠",
    OUT_OF_BOARD: "出板框",
    NON_STANDARD_ANGLE: "倒字朝向",
    UNDERSIZED_TEXT: "字号过小",
    FONT_NORMALIZED: "统一字高",
    STROKE_NORMALIZED: "统一线宽",
    NEIGHBOR_NUDGE: "邻域避让",
    REPACK: "全局重排",
  };

  const DIFF_STATUS_LABELS = {
    OK: "通过",
    WARN: "线长超差",
    UNROUTED: "未布线",
  };

  const EDA_MODE_LABELS = {
    HALF_OFFLINE: "半离线模式",
    OFFLINE: "全离线模式",
    ONLINE: "在线模式",
  };

  const PROJECT_SOURCE_LABELS = {
    "eda-session": "当前打开",
    recent: "最近添加",
    samples: "内置示例",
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

  function metricRow(label, sub, pillText, tone) {
    const row = el("div", "metric-row");
    const left = el("div", "metric-name");
    left.appendChild(el("span", "", label));
    if (sub) left.appendChild(el("span", "metric-sub", sub));
    row.appendChild(left);
    row.appendChild(badge(pillText, tone));
    return row;
  }

  function detailsList(summaryText, items) {
    if (!items || !items.length) return null;
    const det = el("details", "card-details");
    det.appendChild(el("summary", "", summaryText));
    const list = el("div", "detail-list");
    items.forEach((line) => list.appendChild(el("div", "detail-item", line)));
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
      if (silk.via_overlap_count) silkParts.push("压过孔 " + silk.via_overlap_count);
      if (silk.silk_overlap_count) silkParts.push("丝印互叠 " + silk.silk_overlap_count);
      if (silk.out_of_board_count) silkParts.push("出板框 " + silk.out_of_board_count);
      if (silk.non_standard_angle_count) silkParts.push("倒字朝向 " + silk.non_standard_angle_count);
      if (silk.undersized_text_count) silkParts.push("字号偏小 " + silk.undersized_text_count);
      recs.push({
        mode: "auto",
        priority: silkConf > 0 ? "P0" : "P1",
        title: silkConf > 0 ? "自动重排丝印，消除 " + silkConf + " 处空间冲突" : "统一规范 " + silkIssues + " 处丝印朝向与字号",
        reason: (silkParts.length ? "检测到 " + silkParts.join(" · ") + "，" : "") + "可自动无碰撞重排并统一 0°/90° 朝向。",
        action: { kind: "run", command: "silkscreen", options: {}, dry_run: true, button_label: "一键预览丝印重排" },
      });
    }
    const angTot = ang.total || 0;
    const acuteCnt = ang.acute_count || 0;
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
    if ((gnd.warnings || []).length) {
      recs.push({
        mode: "manual",
        priority: "P1",
        title: "处理 " + gnd.warnings.length + " 项多地系统告警",
        reason: String(gnd.warnings[0] || ""),
        action: { kind: "advise", focus: "M5", button_label: "生成多地整改建议" },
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

  function renderAudit(res, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    (res.boards || []).forEach((b) => {
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", (b.pcb_title || res.project || "PCB") + " · 全面体检"));
      const st = b.stats || {};
      head.appendChild(badge((st.components || 0) + " 器件", ""));
      card.appendChild(head);

      const stats = el("div", "stats-row");
      stats.appendChild(el("span", "", "导线 " + (st.tracks || 0)));
      stats.appendChild(el("span", "", "· 过孔 " + (st.vias || 0)));
      stats.appendChild(el("span", "", "· 铺铜 " + (st.pours || 0)));
      stats.appendChild(el("span", "", "· 网络 " + (st.nets || 0)));
      card.appendChild(stats);

      const silk = b.M1_silkscreen_audit || {};
      const ang = b.M2_right_acute_angles || {};
      const dec = b.M3_decoupling_audit || {};
      const diffs = b.M4_diff_pairs || [];
      const gnd = b.M5_ground_system || {};
      const diffWarns = diffs.filter((d) => d.status !== "OK").length;
      const gndWarns = (gnd.warnings || []).length;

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
          "丝印冲突",
          "压焊盘 " + (silk.pad_overlap_count || 0)
            + " · 压过孔 " + (silk.via_overlap_count || 0)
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
          "直角/锐角走线",
          angSub,
          angTot > 0 ? angTot + " 处" : "通过",
          angTot > 0 ? "warn" : "ok"
        )
      );
      const decCnt = dec.issue_count || 0;
      const decTypes = formatCounts(dec.counts_by_type, DECOUPLE_LABELS);
      list.appendChild(
        metricRow(
          "去耦电容拓扑",
          decTypes || "已检 " + (dec.checked_ic_pins || 0) + " 个电源引脚",
          decCnt > 0 ? decCnt + " 告警" : "通过",
          decCnt > 0 ? "warn" : "ok"
        )
      );
      list.appendChild(
        metricRow(
          "差分对等长",
          diffs.length ? "已识别 " + diffs.length + " 组" : "未检测到差分对",
          diffWarns > 0 ? diffWarns + " 超差" : diffs.length ? "通过" : "无",
          diffWarns > 0 ? "warn" : diffs.length ? "ok" : ""
        )
      );
      list.appendChild(
        metricRow(
          "多地系统",
          "单点桥接器件 " + (gnd.bridge_components || []).length + " 个",
          gndWarns > 0 ? gndWarns + " 告警" : "通过",
          gndWarns > 0 ? "warn" : "ok"
        )
      );
      card.appendChild(list);

      const detailLines = [];
      ((silk.samples || {}).out_of_board || []).slice(0, 4).forEach((s) => {
        detailLines.push("[丝印出板框] " + s.designator + "：" + (s.detail || "超出板框安全边界"));
      });
      ((silk.samples || {}).pad_overlaps || []).slice(0, 4).forEach((s) => {
        detailLines.push("[丝印压焊盘] " + s.designator + " 压住 " + (s.pad || "焊盘"));
      });
      ((silk.samples || {}).via_overlaps || []).slice(0, 3).forEach((s) => {
        detailLines.push("[丝印压过孔] " + s.designator);
      });
      ((silk.samples || {}).silk_overlaps || []).slice(0, 3).forEach((s) => {
        detailLines.push("[丝印互叠] " + s.a + " 与 " + s.b + " 重叠");
      });
      (dec.samples || []).slice(0, 5).forEach((d) => {
        const kind = DECOUPLE_LABELS[d.issue] || d.issue || "去耦告警";
        const loc = d.ic + (d.pin ? "." + d.pin : "");
        detailLines.push("[去耦·" + kind + "] " + loc + " (" + d.net + ")" + (d.detail ? " " + d.detail : ""));
      });
      diffs.forEach((d) => {
        const stLabel = DIFF_STATUS_LABELS[d.status] || d.status;
        detailLines.push("[差分对·" + stLabel + "] " + d.pos_net + " / " + d.neg_net + " 线长差 " + d.skew_mm + "mm（" + d.pos_length_mm + " / " + d.neg_length_mm + "mm）");
      });
      (gnd.warnings || []).forEach((w) => detailLines.push("[多地系统] " + w));
      const det = detailsList("展开问题明细（" + detailLines.length + " 条）", detailLines);
      if (det) card.appendChild(det);

      // Smart Next-Step Recommendations (also synthesized for previously cached audit cards)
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
      } else {
        const actBar = el("div", "card-actions");
        if ((silk.total_issue_count || 0) > 0) {
          const b1 = el("button", "btn-secondary-sm", "预览丝印重排");
          b1.type = "button";
          b1.addEventListener("click", () => actions.quickRun("silkscreen"));
          actBar.appendChild(b1);
        }
        if (angTot > 0) {
          const b2 = el("button", "btn-secondary-sm", "预览 45° 倒角");
          b2.type = "button";
          b2.addEventListener("click", () => actions.quickRun("chamfer"));
          actBar.appendChild(b2);
        }
        if (actBar.childElementCount) card.appendChild(actBar);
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

  function renderConfirmBar(meta, actions) {
    const bar = el("div", "confirm-bar");
    const info = el("div", "confirm-info", "预览模式 · 尚未修改工程文件");
    info.appendChild(el("small", "", "确认后将自动备份原工程并执行官方格式校验，异常自动回滚"));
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

  function renderSilkscreen(res, meta, actions) {
    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "8px";
    (res.boards || []).forEach((b) => {
      const s = b.summary || {};
      const card = el("div", "card");
      const head = el("div", "card-head");
      head.appendChild(el("span", "", "丝印全局自动排版"));
      head.appendChild(badge(res.dry_run ? "预览" : "已写回", res.dry_run ? "warn" : "ok"));
      card.appendChild(head);

      const list = el("div", "metric-list");
      const bf = b.before || {};
      const af = b.after || {};
      const confSub =
        "下降 " + (s.conflict_reduction_pct ?? 0) + "%"
        + "（焊盘 " + (bf.pad_overlap_count ?? 0) + "→" + (af.pad_overlap_count ?? 0)
        + " · 过孔 " + (bf.via_overlap_count ?? 0) + "→" + (af.via_overlap_count ?? 0)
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
      const lines = (b.applied || []).slice(0, 12).map((a) => {
        const bf = a.from || {};
        const af = a.to || {};
        const rs = (a.reasons || []).map((r) => SILK_REASON_LABELS[r] || r).join("/");
        return (
          a.designator + (rs ? " [" + rs + "]" : "")
          + "：挪动 " + (a.displacement_mil ?? 0) + " mil，角度 " + (bf.angle_deg ?? 0) + "° → " + (af.angle_deg ?? 0) + "°"
        );
      });
      const det = detailsList("挪动明细（展示前 " + lines.length + " / 共 " + (b.applied || []).length + " 项）", lines);
      if (det) card.appendChild(det);

      if (meta.pending_write && (s.applied_count || 0) > 0) {
        card.appendChild(renderConfirmBar(meta, actions));
      } else if (!res.dry_run) {
        const nextBar = el("div", "card-actions");
        const reAudit = el("button", "btn-secondary-sm", "重新一键体检复验");
        reAudit.type = "button";
        reAudit.addEventListener("click", () => actions.quickRun("audit"));
        const valBtn = el("button", "btn-secondary-sm", "执行格式校验");
        valBtn.type = "button";
        valBtn.addEventListener("click", () => actions.quickRun("validate"));
        nextBar.appendChild(reAudit);
        nextBar.appendChild(valBtn);
        card.appendChild(nextBar);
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
      head.appendChild(el("span", "", "安全 45° 自动倒角"));
      head.appendChild(badge(res.dry_run ? "预览" : "已写回", res.dry_run ? "warn" : "ok"));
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
      const lines = (b.applied || []).slice(0, 12).map((a) => {
        const pt = Array.isArray(a.corner_mil) ? a.corner_mil[0] + ", " + a.corner_mil[1] : "";
        return (a.net || "走线") + "（层 " + a.layerId + "）坐标 (" + pt + ") 切边 " + (a.chamfer_setback_mil ?? 0) + " mil";
      });
      const det = detailsList("倒角明细（展示前 " + lines.length + " / 共 " + (b.applied || []).length + " 处）", lines);
      if (det) card.appendChild(det);

      const skipLines = (b.skipped || []).slice(0, 12).map((sk) => {
        const pt = Array.isArray(sk.corner_mil) ? sk.corner_mil[0] + ", " + sk.corner_mil[1] : "";
        const label = CHAMFER_SKIP_LABELS[sk.reason_code] || sk.reason_code;
        return "[" + label + "] " + (sk.net || "走线") + "（层 " + sk.layerId + "，" + pt + "）：" + (sk.detail || "");
      });
      const skipDet = detailsList("跳过原因明细（展示前 " + skipLines.length + " / 共 " + (b.skipped || []).length + " 处）", skipLines);
      if (skipDet) card.appendChild(skipDet);

      if (meta.pending_write && (s.applied_count || 0) > 0) {
        card.appendChild(renderConfirmBar(meta, actions));
      } else if (!res.dry_run) {
        const nextBar = el("div", "card-actions");
        const reAudit = el("button", "btn-secondary-sm", "重新一键体检复验");
        reAudit.type = "button";
        reAudit.addEventListener("click", () => actions.quickRun("audit"));
        const valBtn = el("button", "btn-secondary-sm", "执行格式校验");
        valBtn.type = "button";
        valBtn.addEventListener("click", () => actions.quickRun("validate"));
        nextBar.appendChild(reAudit);
        nextBar.appendChild(valBtn);
        card.appendChild(nextBar);
      }
      wrap.appendChild(card);
    });
    wrap.appendChild(rawJsonDetails(res));
    return wrap;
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
    head.appendChild(el("span", "", res.title || "整改方案"));
    head.appendChild(badge(res.source === "rules" ? "工程清单" : res.source, "accent"));
    card.appendChild(head);

    const list = el("div", "advice-list");
    (res.steps || []).forEach((step, idx) => {
      list.appendChild(el("div", "advice-step", (idx + 1) + ". " + step));
    });
    card.appendChild(list);

    const actBar = el("div", "card-actions");
    const reAudit = el("button", "btn-secondary-sm", "改完后重新一键体检");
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
      if (command === "audit") return renderAudit(result, actions);
      if (command === "silkscreen") return renderSilkscreen(result, meta, actions);
      if (command === "chamfer") return renderChamfer(result, meta, actions);
      if (command === "validate") return renderValidate(result);
      if (command === "doctor") return renderDoctor(result, actions);
      if (command === "projects") return renderProjects(result, actions);
      if (command === "advise") return renderAdvise(result, actions);
      return null;
    },
  };
})(window);
