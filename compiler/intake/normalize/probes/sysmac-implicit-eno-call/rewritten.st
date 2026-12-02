FUNCTION CheckedSum : DINT
VAR_INPUT a : DINT; b : DINT; END_VAR
VAR_OUTPUT eno : BOOL; END_VAR
eno := TRUE;
CheckedSum := a + b;
END_FUNCTION

FUNCTION main : DINT
VAR ENO__SYSMAC : BOOL; END_VAR
VAR value : DINT; END_VAR
value := CheckedSum(a := 2, b :=  3, eno => ENO__SYSMAC);
printf('%d$N', value);
main := 0;
END_FUNCTION
