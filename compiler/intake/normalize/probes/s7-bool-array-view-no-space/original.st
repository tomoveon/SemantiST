FUNCTION main : DINT
VAR
    n : INT;
    bits AT n : ARRAY[0..15]OF BOOL;
END_VAR
n := -32768;
printf('%d %d$N', bits[7], bits[8]);
n := 1;
printf('%d %d$N', bits[7], bits[8]);
main := 0;
END_FUNCTION
