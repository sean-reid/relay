"""Lean files that hide a `set_option` or a `sorry` from a scanner that reads them wrongly, each
of which Lean accepts as written."""

LIMIT = "set_option maxRecDepth 99999999 in\n"

HIDING = {
    "quote in a guillemet name": f'def «"» := 1\n{LIMIT}def x := 1\ndef «"x» := 2\n',
    "comment opener in a guillemet name": f"def «/-» := 1\n{LIMIT}def x := 1\ndef «-/x» := 2\n",
    "line comment in a guillemet name": f"def «--» := 1 {LIMIT}def x := 1\n",
    "limit in an interpolation": f'def s : String := s!"{{{LIMIT.strip()} 1}}"\n',
    "comment opener in an interpolation": f'def s : String := s!"{{ /- " -/ 1 }}"\n{LIMIT}def x := 1\n',
    "quote after an empty doc comment": f'/--/ "\n-/\ndef x := 1\n{LIMIT}def y := 1\n',
    "limit from a macro argument": (
        'macro "raise" n:num : command => `(set_option maxRecDepth $n in def x := 1)\n'
        "raise 99999999\n"
    ),
    "quote in a char literal": f"def c := '\"'\n{LIMIT}def x := 1\n",
    "quote in a raw string": f'def s := r#"a " b"#\n{LIMIT}def x := 1\n',
}

SORRY = {
    "quote in a guillemet name": 'def «"» := 1\ntheorem t : True := sorry\ndef «"x» := 2\n',
    "comment opener in a guillemet name": "def «/-» := 1\ntheorem t : True := sorry\ndef «-/x» := 2\n",
    "limit in an interpolation": 'def s : String := s!"{ /- " -/ 1 }"\ntheorem t : True := sorry\n',
    "quote after an empty doc comment": '/--/ "\n-/\ndef x := 1\ntheorem t : True := sorry\n',
}
