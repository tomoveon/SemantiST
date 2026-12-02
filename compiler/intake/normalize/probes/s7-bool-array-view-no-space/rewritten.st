FUNCTION main : DINT
VAR
    n : INT;
    (* bits AT n : ARRAY[0..15]OF BOOL; *)
END_VAR
n := -32768;
printf('%d %d$N', n.%X15, n.%X0);
n := 1;
printf('%d %d$N', n.%X15, n.%X0);
main := 0;
END_FUNCTION
