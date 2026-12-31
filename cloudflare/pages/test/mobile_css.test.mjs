import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../static/css/app.css', import.meta.url), 'utf8');

test('cards never clip overflowing content', () => {
  const cardRule = css.match(/\.card\s*\{[^}]*\}/);
  assert.ok(cardRule, 'expected a .card rule');
  assert.doesNotMatch(cardRule[0], /overflow\s*:\s*hidden/);
});

test('long values wrap inside cards instead of overflowing', () => {
  assert.match(css, /\.card-head,\s*\.card-body,\s*\.list,\s*\.empty\s*\{\s*overflow-wrap:\s*anywhere;/);
});

test('flush card children keep their corners inside the card radius', () => {
  assert.match(css, /\.card > \.panel--full,\s*\.card > \.table-wrap\s*\{\s*border-radius:\s*calc\(var\(--radius\) - 1px\);/);
});

test('textareas auto-grow to fit their content', () => {
  const textareaRule = css.match(/textarea\.input\s*\{[^}]*field-sizing[^}]*\}/);
  assert.ok(textareaRule, 'expected a textarea.input rule with field-sizing');
  assert.match(textareaRule[0], /field-sizing:\s*content/);
  assert.match(textareaRule[0], /overflow-wrap:\s*anywhere/);
});

test('input-with-action stacks on narrow phones', () => {
  assert.match(css, /@media \(max-width: 560px\)\s*\{\s*\.input-with-action\s*\{\s*flex-wrap:\s*wrap;/);
  assert.match(css, /\.input-with-action > \.input\s*\{\s*flex:\s*1 1 100%;/);
});

test('interactive elements remove the double-tap zoom delay', () => {
  assert.match(css, /touch-action:\s*manipulation/);
});

test('coarse pointers get a tap highlight and 16px form text', () => {
  assert.match(css, /@media \(pointer: coarse\)\s*\{[^}]*-webkit-tap-highlight-color/);
  assert.match(css, /@media \(pointer: coarse\)\s*\{\s*input,\s*select,\s*textarea\s*\{\s*font-size:\s*16px;/);
});

test('fixed mobile navigation never covers page content', () => {
  assert.match(css, /--bottom-bar-space:\s*calc\(88px \+ env\(safe-area-inset-bottom\)\)/);
  assert.match(css, /scroll-padding-bottom:\s*var\(--bottom-bar-space\)/);
  assert.match(css, /100dvh/);
});
