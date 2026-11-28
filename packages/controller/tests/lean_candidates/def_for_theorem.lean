import Mathlib

/-- The sum of two even natural numbers is even. -/
def even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 :=
  ⟨ha.add hb, Nat.even_iff.mp (ha.add hb)⟩
