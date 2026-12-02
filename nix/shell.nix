{
  mkShell,
  nixfmt,
  ruff,
  pyrefly,
  mailfs,
}:

mkShell {
  inputsFrom = [ mailfs ];
  packages = [
    nixfmt
    ruff
    pyrefly
  ];
}
