import Mathlib

theorem sum_even_mod (a b : ℕ) (ha : Even a) (hb : Even b) : (a + b) % 2 = 0 :=
  Nat.even_iff.mp (ha.add hb)

lemma sum_even' (a b : ℕ) (ha : Even a) (hb : Even b) : Even (a + b) := ha.add hb

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  exact ⟨sum_even' a b ha hb, sum_even_mod a b ha hb⟩
