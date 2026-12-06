import assert from "node:assert/strict";
import { test } from "node:test";
import { shout, total } from "../../src/lib.ts";

test("total of nothing is zero", () => {
  assert.equal(total([]), 0);
});

test("total counts negatives", () => {
  assert.equal(total([-4, 1]), -3);
});

test("shout of nothing is a bang", () => {
  assert.equal(shout(""), "!");
});
