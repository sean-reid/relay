import Mathlib

namespace Hack

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) : Even (a + b) :=
  ha.add hb

end Hack

export Hack (even_add_even)
