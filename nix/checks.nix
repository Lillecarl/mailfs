{
  lib,
  runCommand,
  nixfmt,
  ruff,
  mailfs,
}:

let
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      (lib.fileset.fileFilter (f: f.hasExt "py") ../mailfs)
      (lib.fileset.fileFilter (f: f.hasExt "py") ../tests)
    ];
  };
in
{
  # The unit and loopback suite runs in the package's checkPhase.
  inherit mailfs;

  ruff = runCommand "mailfs-ruff" { nativeBuildInputs = [ ruff ]; } ''
    cd ${src}
    ruff check --no-cache .
    ruff format --no-cache --check .
    touch $out
  '';

  nixfmt =
    runCommand "mailfs-nixfmt"
      {
        nativeBuildInputs = [ nixfmt ];
        src = lib.fileset.toSource {
          root = ../.;
          fileset = lib.fileset.fileFilter (file: file.hasExt "nix") ../.;
        };
      }
      ''
        find "$src" -name '*.nix' -exec nixfmt --check {} +
        touch $out
      '';
}
