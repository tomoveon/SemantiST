FUNCTION Checked : DINT
VAR_OUTPUT eno : BOOL; END_VAR
VAR_INPUT x : DINT; END_VAR
eno := TRUE;
IF x < 0 THEN
    eno := FALSE;
    Checked := -1;
    RETURN;
END_IF;
Checked := x;
END_FUNCTION

FUNCTION main : DINT
VAR good : BOOL; bad : BOOL; value : DINT; END_VAR
value := Checked(x := 5, eno => good);
value := Checked(x := -1, eno => bad);
printf('%d %d$N', BOOL_TO_DINT(good), BOOL_TO_DINT(bad));
main := 0;
END_FUNCTION
