// Versioned shift state for the Night Medic dispatcher.
//
// Older night-shift-state.json files have no version field and may be missing
// fields added later. normalizeState loads them tolerantly: every missing or
// mistyped field falls back to the supplied default and the result is always
// written back at CURRENT_STATE_VERSION.

export const CURRENT_STATE_VERSION = 1;

export interface ShiftState {
  version: number;
  startedAt: string;
  deadline: string;
  rounds: number;
  checkpoints: number;
  retryUsed: boolean;
  findingsUsed?: number;
  gateMode: string;
  lastCheckpointAt: string;
  ended?: boolean;
}

export interface StateDefaults {
  startedAt: string;
  deadline: string;
  gateMode: string;
  lastCheckpointAt: string;
}

export function normalizeState(raw: unknown, defaults: StateDefaults): ShiftState {
  const record =
    typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : {};
  const str = (value: unknown, fallback: string): string =>
    typeof value === "string" ? value : fallback;
  const count = (value: unknown, fallback: number): number =>
    typeof value === "number" && Number.isFinite(value)
      ? Math.max(0, Math.trunc(value))
      : fallback;

  const state: ShiftState = {
    version: CURRENT_STATE_VERSION,
    startedAt: str(record.startedAt, defaults.startedAt),
    deadline: str(record.deadline, defaults.deadline),
    rounds: count(record.rounds, 0),
    checkpoints: count(record.checkpoints, 0),
    retryUsed: typeof record.retryUsed === "boolean" ? record.retryUsed : false,
    gateMode: str(record.gateMode, defaults.gateMode),
    lastCheckpointAt: str(record.lastCheckpointAt, defaults.lastCheckpointAt)
  };
  if (typeof record.findingsUsed === "number" && Number.isFinite(record.findingsUsed)) {
    state.findingsUsed = Math.max(0, Math.trunc(record.findingsUsed));
  }
  if (record.ended === true) {
    state.ended = true;
  }
  return state;
}
