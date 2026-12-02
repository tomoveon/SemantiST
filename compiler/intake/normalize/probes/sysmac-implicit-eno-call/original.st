FUNCTION CheckedSum : DINT
VAR_INPUT a : DINT; b : DINT; END_VAR
VAR_OUTPUT eno : BOOL; END_VAR
eno := TRUE;
CheckedSum := a + b;
END_FUNCTION

FUNCTION main : DINT
VAR value : DINT; END_VAR
value := CheckedSum(2, 3);
printf('%d$N', value);
main := 0;
END_FUNCTION
