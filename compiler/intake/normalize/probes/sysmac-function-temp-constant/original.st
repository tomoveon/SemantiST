FUNCTION lookup : DINT
VAR_INPUT
    index : INT;
END_VAR
VAR_TEMP CONSTANT
    values : ARRAY[0..2] OF DINT := [3, 5, 7];
END_VAR
lookup := values[index];
END_FUNCTION

FUNCTION main : DINT
printf('%d$N', lookup(1));
main := 0;
END_FUNCTION
