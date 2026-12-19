import React, { useEffect, useState } from "react";
import { studioApi } from "../api/client";
import type {
  AutoLevel,
  ManualSwitch,
  PermissionExperienceResponse,
  PermissionMode,
  RepairSettings,
} from "../types/studio";

const MANUAL_SWITCHES: Array<[ManualSwitch, string]> = [
  ["agnd_dgnd_connection", "AGND/DGND 连接"],
  ["ground_net_merge", "地网合并"],
  ["unconfirmed_pour", "修改未确认铺铜"],
  ["reference_layer_change", "参考层变更"],
];

const AUTO_LEVELS: Array<[AutoLevel, string, string]> = [
  ["conservative", "保守", "丝印/倒角/落平面地过孔/缝合孔"],
  ["balanced", "均衡", "加铺铜/参考层（须 DRC 对比）"],
  ["aggressive", "激进", "加布局移动（须布局判断门）"],
];

const PERMISSION_MODES: Array<[PermissionMode, string, string]> = [
  ["read_only", "只读模式", "零写，仅预演"],
  ["authorized", "授权更改", "逐项人工确认"],
  ["auto_review", "自动审查", "经验桶达标才自动"],
  ["full_access", "完全权限", "批量放行，硬清单仍需开关"],
];

interface RepairModeControlsProps {
  settings: RepairSettings;
  onChange: (next: RepairSettings) => void;
  /** Bump to re-read auto-review progress (e.g. after an apply). */
  refreshKey?: number;
}

/** Studio repair-mode wiring (stage 5): manual four switches, auto
 * three levels, permission four modes.  Settings are passed through
 * to selective-fix options by the caller; the backend whitelist /
 * permission gates decide what actually runs. */
export const RepairModeControls: React.FC<RepairModeControlsProps> = ({
  settings,
  onChange,
  refreshKey = 0,
}) => {
  const [experience, setExperience] =
    useState<PermissionExperienceResponse | null>(null);
  const [experienceError, setExperienceError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    studioApi
      .getPermissionExperience()
      .then((res) => {
        if (!cancelled) {
          setExperience(res);
          setExperienceError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setExperienceError(err instanceof Error ? err.message : String(err));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [refreshKey, settings.permissionMode]);

  const toggleSwitch = (sw: ManualSwitch) => {
    const has = settings.manualSwitches.includes(sw);
    onChange({
      ...settings,
      manualSwitches: has
        ? settings.manualSwitches.filter((s) => s !== sw)
        : [...settings.manualSwitches, sw],
    });
  };

  const unlock = experience?.unlock;

  return (
    <div
      data-repair-mode-controls="true"
      className="space-y-2 rounded-xl border border-black/[0.08] bg-black/[0.025] p-2 dark:border-white/[0.08] dark:bg-white/[0.03]"
    >
      <div className="flex items-center justify-between text-[11px]">
        <span className="font-medium text-zinc-700 dark:text-zinc-200">修复模式</span>
        <div className="flex gap-1">
          {(
            [
              ["manual", "手动"],
              ["auto", "自动"],
            ] as const
          ).map(([mode, label]) => (
            <button
              key={mode}
              type="button"
              onClick={() => onChange({ ...settings, repairMode: mode })}
              className={`rounded-md px-2 py-0.5 transition ${
                settings.repairMode === mode
                  ? "bg-zinc-900 font-medium text-white dark:bg-zinc-100 dark:text-zinc-950"
                  : "text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.07]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {settings.repairMode === "manual" ? (
        <div className="grid grid-cols-2 gap-1">
          {MANUAL_SWITCHES.map(([sw, label]) => (
            <label
              key={sw}
              className="flex items-center gap-1.5 rounded-lg bg-black/[0.03] px-2 py-1 text-[11px] text-zinc-700 dark:bg-white/[0.04] dark:text-zinc-300"
            >
              <input
                type="checkbox"
                checked={settings.manualSwitches.includes(sw)}
                onChange={() => toggleSwitch(sw)}
                className="accent-zinc-900 dark:accent-zinc-100"
              />
              {label}
            </label>
          ))}
          <div className="col-span-2 text-[10px] leading-relaxed text-zinc-500 dark:text-zinc-400">
            四开关为显式授权（写入审计）；对应修复器未实现的动作仍会被拒并说明，不会假修复。
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-3 gap-1">
          {AUTO_LEVELS.map(([level, label, hint]) => (
            <button
              key={level}
              type="button"
              title={hint}
              onClick={() => onChange({ ...settings, autoLevel: level })}
              className={`rounded-lg px-1 py-1 text-[11px] transition ${
                settings.autoLevel === level
                  ? "bg-zinc-900 font-medium text-white dark:bg-zinc-100 dark:text-zinc-950"
                  : "bg-black/[0.03] text-zinc-600 hover:bg-black/[0.06] dark:bg-white/[0.04] dark:text-zinc-300"
              }`}
            >
              {label}
              <span className="block text-[9px] font-normal opacity-70">{hint}</span>
            </button>
          ))}
        </div>
      )}

      <div className="flex items-center justify-between text-[11px]">
        <span className="font-medium text-zinc-700 dark:text-zinc-200">权限模式</span>
      </div>
      <div className="grid grid-cols-4 gap-1">
        {PERMISSION_MODES.map(([mode, label, hint]) => (
          <button
            key={mode}
            type="button"
            title={hint}
            onClick={() => onChange({ ...settings, permissionMode: mode })}
            className={`rounded-lg px-1 py-1 text-[11px] transition ${
              settings.permissionMode === mode
                ? "bg-zinc-900 font-medium text-white dark:bg-zinc-100 dark:text-zinc-950"
                : "bg-black/[0.03] text-zinc-600 hover:bg-black/[0.06] dark:bg-white/[0.04] dark:text-zinc-300"
            }`}
          >
            {label}
          </button>
        ))}
      </div>
      <div className="text-[10px] leading-relaxed text-zinc-500 dark:text-zinc-400">
        {PERMISSION_MODES.find(([m]) => m === settings.permissionMode)?.[2]}
        {settings.permissionMode === "auto_review" &&
          "；未选中项时以全部可修为候选池，低置信/硬清单/REVIEW·UNKNOWN 回退逐项。"}
        {settings.permissionMode === "full_access" &&
          "；未选中项时批量处理全部可修，事务回滚与审计保留。"}
      </div>

      {settings.permissionMode === "auto_review" && (
        <div className="rounded-lg bg-black/[0.03] px-2 py-1.5 text-[11px] text-zinc-700 dark:bg-white/[0.04] dark:text-zinc-300">
          {experienceError ? (
            <span>自动审查进度读取失败：{experienceError}</span>
          ) : !unlock ? (
            <span>正在读取自动审查进度…</span>
          ) : unlock.unlocked ? (
            <span>
              自动审查已解锁：人工决定 {unlock.human_decisions} 次（跨{" "}
              {unlock.sessions} 会话 / {unlock.boards} 板）；各经验桶仍须单独达标。
            </span>
          ) : (
            <>
              <div className="flex items-center justify-between">
                <span>
                  自动审查未解锁：人工决定 {unlock.human_decisions}/
                  {unlock.required_decisions}
                </span>
                <span className="text-zinc-500 dark:text-zinc-400">
                  {unlock.sessions} 会话 · {unlock.boards} 板（须{" "}
                  {unlock.required_sessions_or_boards}）
                </span>
              </div>
              <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-black/[0.08] dark:bg-white/[0.1]">
                <div
                  className="h-full rounded-full bg-amber-500 transition-all"
                  style={{
                    width: `${Math.min(
                      100,
                      (unlock.human_decisions / unlock.required_decisions) * 100
                    )}%`,
                  }}
                />
              </div>
            </>
          )}
        </div>
      )}

      <label className="flex items-center justify-between text-[11px] text-zinc-700 dark:text-zinc-300">
        <span>原生 DRC 前后对比（须 lceda-pro，失败整批回滚）</span>
        <input
          type="checkbox"
          checked={settings.verifyDrc}
          onChange={(e) => onChange({ ...settings, verifyDrc: e.target.checked })}
          className="accent-zinc-900 dark:accent-zinc-100"
        />
      </label>
    </div>
  );
};
