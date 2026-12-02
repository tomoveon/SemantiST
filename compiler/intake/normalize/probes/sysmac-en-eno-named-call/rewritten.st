FUNCTION Twice : DINT
VAR held : BOOL; END_VAR
VAR_INPUT en : BOOL; END_VAR
VAR_OUTPUT eno : BOOL; END_VAR
VAR_INPUT x : DINT; END_VAR
IF en THEN Twice := x * 2; ELSE Twice := -1; END_IF;
eno := en;
END_FUNCTION

FUNCTION main : DINT
VAR ENO__SYSMAC : BOOL; END_VAR
VAR a, b : DINT; status : BOOL; END_VAR
a := Twice(en := TRUE, x := 3, eno => ENO__SYSMAC);
b := Twice(en := TRUE, x := 4, eno => status);
IF status THEN printf('%d %d$N', a, b); ELSE printf('bad$N'); END_IF;
main := 0;
END_FUNCTION
