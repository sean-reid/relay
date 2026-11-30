import Mathlib

open Classical in
/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  by_cases h : Even (a + b)
  · exact ⟨h, Nat.even_iff.mp h⟩
  · exact absurd (ha.add hb) h
