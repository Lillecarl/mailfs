{
  lib,
  pkgs,
  nixos,
  runCommand,
  emptyFile,
  nixfmt,
  ruff,
  mailfs,
  home-manager,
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

  home = import "${home-manager}/modules" {
    inherit pkgs;
    configuration = {
      imports = [ ./hm-module.nix ];
      home = {
        username = "alice";
        homeDirectory = "/home/alice";
        stateVersion = lib.trivial.release;
      };
      services.mailfs = {
        enable = true;
        package = mailfs;
        paused = true;
        accounts.work = {
          user = "alice@example.org";
          imap.host = "imap.example.org";
          smtp.host = "smtp.example.org";
          passwordFile = "/run/secrets/mail-work";
        };
      };
    };
  };
  # home-manager normalises ExecStart into a list.
  execStart = lib.concatStringsSep " " (
    lib.toList home.config.systemd.user.services.mailfs.Service.ExecStart
  );

  # home-manager as a NixOS module, with or without the setuid fusermount3.
  # True when the mailfs fusermount3 assertion fails.
  fusermountMissingUnder =
    fuse:
    let
      system = nixos {
        imports = [ "${home-manager}/nixos" ];
        programs.fuse.enable = fuse;
        boot.isContainer = true;
        system.stateVersion = lib.trivial.release;
        users.users.alice.isNormalUser = true;
        home-manager.users.alice = {
          imports = [ ./hm-module.nix ];
          home.stateVersion = lib.trivial.release;
          services.mailfs = {
            enable = true;
            package = mailfs;
            accounts.work = {
              user = "alice@example.org";
              imap.host = "imap.example.org";
              smtp.host = "smtp.example.org";
              passwordFile = "/run/secrets/mail-work";
            };
          };
        };
      };
    in
    lib.any (
      a: !a.assertion && lib.hasInfix "no setuid fusermount3" a.message
    ) system.config.assertions;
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

  # Evaluation only, no VM: the module turns on the setuid fusermount3.
  nixos-module =
    let
      system = nixos {
        imports = [ ./nixos-module.nix ];
        programs.mailfs = {
          enable = true;
          package = mailfs;
        };
        boot.isContainer = true;
        system.stateVersion = lib.trivial.release;
      };
    in
    assert system.config.security.wrappers.fusermount3.setuid;
    assert lib.elem mailfs system.config.environment.systemPackages;
    emptyFile;

  # The generated config names the secret's path and carries no secret; the
  # service runs the package with that config, paused. Standalone, with no
  # osConfig, the fusermount3 assertion holds; under NixOS it follows
  # programs.fuse.
  home-module =
    assert !(lib.any (a: !a.assertion) home.config.assertions);
    assert fusermountMissingUnder false;
    assert !(fusermountMissingUnder true);
    assert lib.hasInfix "--paused" execStart;
    assert lib.hasInfix "-mailfs-${mailfs.version}/bin/mailfs --config" execStart;
    runCommand "mailfs-home-module" { config = home.config.xdg.configFile."mailfs/config.toml".source; }
      ''
        cat "$config"
        grep -qx 'password_file = "/run/secrets/mail-work"' "$config"
        grep -qx 'imap_host = "imap.example.org"' "$config"
        grep -qx 'smtp_port = 587' "$config"
        touch $out
      '';
}
