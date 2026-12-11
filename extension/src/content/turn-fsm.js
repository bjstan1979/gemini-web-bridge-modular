/*
 * Explicit Finite State Machine (FSM) for Gemini Web turn execution.
 *
 * Replaces scattered boolean flags with deterministic state transitions driven
 * by combined network-stream signals (from net-observer.js) and DOM signals.
 */
(function (root) {
  'use strict';

  const STATES = Object.freeze({
    IDLE: 'IDLE',
    SUBMITTING: 'SUBMITTING',
    THINKING: 'THINKING',
    STREAMING: 'STREAMING',
    TOOL_EXEC: 'TOOL_EXEC',
    WAITING_APPROVAL: 'WAITING_APPROVAL',
    SETTLING: 'SETTLING',
    COMPLETED: 'COMPLETED',
    ERROR: 'ERROR',
    CANCELLED: 'CANCELLED'
  });

  function createTurnFSM(opts) {
    const cfg = opts || {};
    const settleMs = Number(cfg.settleMs !== undefined ? cfg.settleMs : 1600);
    const netStreamSettleMs = Number(cfg.netStreamSettleMs !== undefined ? cfg.netStreamSettleMs : 250);
    const netToolSettleMs = Number(cfg.netToolSettleMs !== undefined ? cfg.netToolSettleMs : 1500);
    const netSpinnerGraceMs = Number(cfg.netSpinnerGraceMs !== undefined ? cfg.netSpinnerGraceMs : 1500);
    const toolHandoffGraceMs = Number(cfg.toolHandoffGraceMs !== undefined ? cfg.toolHandoffGraceMs : 3500);
    const staticSpinnerGraceMs = Number(cfg.staticSpinnerGraceMs !== undefined ? cfg.staticSpinnerGraceMs : 6000);
    const approvalNoticeMs = Number(cfg.approvalNoticeMs !== undefined ? cfg.approvalNoticeMs : 2500);

    let state = STATES.SUBMITTING;
    let seenActivity = false;
    let wasBusy = false;
    let toolOrApprovalSeen = false;
    let hadApprovalCard = false;
    let approvalFirstSeenAt = 0;

    return {
      STATES: STATES,

      getState: function () {
        return state;
      },

      markActivity: function () {
        seenActivity = true;
      },

      markTerminal: function (nextState) {
        state = nextState;
      },

      step: function (sig) {
        const now = Number(sig.now || Date.now());
        const stopVisible = !!sig.stopVisible;
        const activeCardsCount = Number(sig.activeCardsCount || 0);
        const toolExecSpinning = !!sig.toolExecSpinning;
        const spinning = !!sig.spinning;
        const hasToolCardInResp = !!sig.hasToolCardInResp;
        const toolCardCount = Number(sig.toolCardCount || 0);
        const netActiveStreams = Number(sig.netActiveStreams || 0);
        const netStreamCleanEnd = !!sig.netStreamCleanEnd;
        const hasText = !!sig.hasText;
        const hasResponseContent = !!sig.hasResponseContent;
        const idleMs = Number(sig.idleMs || 0);
        const elapsedMs = Number(sig.elapsedMs || 0);

        if (stopVisible || activeCardsCount > 0 || spinning || netActiveStreams > 0) {
          seenActivity = true;
        }
        if (
          activeCardsCount > 0 ||
          toolExecSpinning ||
          toolCardCount > 0 ||
          (spinning && hasToolCardInResp)
        ) {
          toolOrApprovalSeen = true;
        }

        if (state === STATES.COMPLETED || state === STATES.ERROR || state === STATES.CANCELLED) {
          return {
            state: state,
            stage: '',
            stageDetail: '',
            resetIdle: false,
            effectiveIdleMs: idleMs,
            canSettleComplete: false
          };
        }

        let stage = '';
        let stageDetail = '';

        if (activeCardsCount > 0) {
          hadApprovalCard = true;
          if (!approvalFirstSeenAt) approvalFirstSeenAt = now;
          if (now - approvalFirstSeenAt >= approvalNoticeMs) {
            state = STATES.WAITING_APPROVAL;
            stage = 'waiting_approval';
            stageDetail = 'Gemini Web is waiting for tool confirmation in browser...';
          } else {
            state = STATES.TOOL_EXEC;
            stage = 'tool_call';
            stageDetail = 'Gemini Web is invoking an MCP tool...';
          }
        } else {
          approvalFirstSeenAt = 0;
          if (toolExecSpinning || (spinning && hasToolCardInResp)) {
            state = STATES.TOOL_EXEC;
            stage = 'tool_call';
            stageDetail = 'Gemini Web is invoking an MCP tool...';
          } else if ((stopVisible || netActiveStreams > 0) && !hasText) {
            state = STATES.THINKING;
            stage = 'thinking';
          } else if ((stopVisible || netActiveStreams > 0) && hasText) {
            state = STATES.STREAMING;
            stage = 'generating';
          } else if (hasResponseContent) {
            state = STATES.SETTLING;
          } else {
            state = seenActivity ? STATES.SETTLING : STATES.SUBMITTING;
          }
        }

        const busyNow = !!(stopVisible || activeCardsCount > 0 || toolExecSpinning || netActiveStreams > 0);
        const resetIdle = wasBusy && !busyNow;
        wasBusy = busyNow;

        const effectiveIdleMs = resetIdle ? 0 : idleMs;
        const baseSettleMs = (hadApprovalCard || toolOrApprovalSeen)
          ? Math.max(settleMs, toolHandoffGraceMs)
          : settleMs;
        const effectiveSettleMs = netStreamCleanEnd
          ? Math.min(baseSettleMs, (hadApprovalCard || toolOrApprovalSeen) ? netToolSettleMs : netStreamSettleMs)
          : baseSettleMs;
        const spinnerGrace = netStreamCleanEnd
          ? Math.min(staticSpinnerGraceMs, Math.max(effectiveSettleMs, netSpinnerGraceMs))
          : Math.max(effectiveSettleMs, staticSpinnerGraceMs);
        const nonToolSpinnerBlocking = spinning && !toolExecSpinning && effectiveIdleMs < spinnerGrace;

        const canFinish = (
          !stopVisible &&
          netActiveStreams === 0 &&
          activeCardsCount === 0 &&
          !toolExecSpinning &&
          !nonToolSpinnerBlocking &&
          (seenActivity || elapsedMs > 4000) &&
          hasResponseContent &&
          effectiveIdleMs >= effectiveSettleMs
        );

        return {
          state: state,
          stage: stage,
          stageDetail: stageDetail,
          resetIdle: resetIdle,
          canFinish: canFinish,
          seenActivity: seenActivity,
          effectiveSettleMs: effectiveSettleMs
        };
      }
    };
  }

  root.GWB_TURN_FSM = Object.freeze({
    STATES: STATES,
    createTurnFSM: createTurnFSM
  });
})(typeof globalThis !== 'undefined' ? globalThis : window);
