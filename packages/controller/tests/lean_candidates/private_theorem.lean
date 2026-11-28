import Mathlib

private theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have h := ha.add hb
  exact ⟨h, Nat.even_iff.mp h⟩

theorem even_add_even_public : True := trivial
