/*
 * Centralized, versioned DOM selector catalog for gemini.google.com.
 *
 * Keeping all Gemini Web UI selectors in one file isolates frontend markup churn
 * from turn-execution and conversation-navigation logic.
 */
(function (root) {
  'use strict';

  root.GWB_SELECTORS = Object.freeze({
    schemaVersion: '2026-12-v1',
    editor: [
      'rich-textarea .ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      '[contenteditable="true"][role="textbox"]',
      'rich-textarea [contenteditable="true"]'
    ].join(', '),
    inputArea: 'input-area-v2, .input-area-container',
    userTurn: 'user-query, .user-query-container, [data-test-id="user-query"]',
    modelResponse: 'model-response',
    responseText: 'message-content, .model-response-text',
    modelThoughts: 'model-thoughts',
    confirmationCards: [
      'remy-confirmation-card-v2',
      'remy-confirmation-card',
      'gem-banner.remy-confirmation-card-v2',
      'gem-banner[class*="confirmation"]',
      '[data-test-id*="confirmation"]'
    ].join(', '),
    extraConfirmationContainers: 'tool-call-card, mat-dialog-container, [role="dialog"], [role="alertdialog"]',
    toolCards: 'remy-confirmation-card-v2, tool-call-card',
    toolSpinners: [
      '.tool-loading',
      '.image-loader',
      'tool-call-card mat-progress-spinner',
      'tool-call-card mat-progress-bar',
      'tool-call-card [role="progressbar"]',
      'tool-call-card .spinner',
      '.tool-call-status mat-progress-spinner',
      '.tool-call-status [role="progressbar"]'
    ].join(', '),
    genericSpinners: [
      'mat-progress-bar',
      'mat-progress-spinner',
      '[role="progressbar"]',
      '.loading-indicator',
      '.tool-loading',
      '.image-loader',
      '.shimmer',
      '[aria-busy="true"]'
    ].join(', '),
    animatedInnerSpinner: [
      'mat-progress-spinner',
      'mat-progress-bar',
      '[role="progressbar"]',
      '.spinner',
      '[class*="spin"]',
      '[class*="pulse"]',
      'svg[class*="spin"]',
      'svg[class*="loader"]'
    ].join(', '),
    conversationTitle: [
      '[data-test-id="conversation-title"]',
      '.conversation-title',
      '.chat-title',
      '[data-test-id="conversation"].selected',
      '.conversation.selected'
    ].join(', '),
    nonAnswerNodes: [
      'model-thoughts',
      'tool-call-card',
      'remy-confirmation-card-v2',
      'remy-confirmation-card',
      '.thoughts-header',
      '.thought-header',
      'button',
      'mat-icon',
      'svg'
    ].join(', '),
    responseMedia: 'img, generated-file, a[download]',
    pageErrors: '.mat-mdc-snack-bar-label, [role="alert"], .error-message, .rate-limit-banner, .quota-banner, message-error'
  });
})(typeof globalThis !== 'undefined' ? globalThis : window);
