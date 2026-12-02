{
  lib,
  python3Packages,
  fuse3,
  makeWrapper,
  dovecot_pigeonhole,
  # Dry runs of Sieve scripts. Off, the closure drops Dovecot (~60 MiB).
  withSieveTest ? true,
}:

let
  sieveEnv = {
    MAILFS_SIEVE_TEST = lib.getExe' dovecot_pigeonhole "sieve-test";
    MAILFS_SIEVE_SETTINGS = "${dovecot_pigeonhole}/lib/dovecot/modules/settings/libpigeonhole_settings.so";
  };
in

python3Packages.buildPythonApplication (finalAttrs: {
  pname = "mailfs";
  version = (lib.importTOML ../pyproject.toml).project.version;
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../LICENSE
      (lib.fileset.fileFilter (f: !f.hasExt "pyc") ../mailfs)
      (lib.fileset.fileFilter (f: !f.hasExt "pyc") ../tests)
    ];
  };

  build-system = [ python3Packages.hatchling ];

  dependencies = with python3Packages; [
    anyio
    pyfuse3
    # password_secret_service: KeePassXC, GNOME Keyring over D-Bus.
    secretstorage
    # The encrypted cache. Its SQLite is SQLCipher's, with FTS5 compiled in.
    sqlcipher3
    trio
  ];

  nativeBuildInputs = [ makeWrapper ];

  nativeCheckInputs = with python3Packages; [
    pytestCheckHook
    trustme
  ];

  # tests/test_sievetest.py runs the real engine when these are set.
  env = lib.optionalAttrs withSieveTest sieveEnv;

  # fusermount3 must be setuid for an unprivileged mount. On NixOS that is
  # /run/wrappers/bin, so the store copy goes last: --prefix would shadow
  # the wrapper and the mount fails with EPERM.
  postFixup = ''
    wrapProgram $out/bin/mailfs --suffix PATH : ${lib.makeBinPath [ fuse3 ]} ${
      lib.optionalString withSieveTest (
        lib.concatStringsSep " " (
          lib.mapAttrsToList (name: value: "--set-default ${name} ${value}") sieveEnv
        )
      )
    }
  '';

  pythonImportsCheck = [
    "mailfs"
    "mailfs.fs"
  ];

  meta = {
    description = "IMAP mailbox as a FUSE filesystem, with an SMTP outbox";
    license = lib.licenses.eupl12;
    mainProgram = "mailfs";
    platforms = lib.platforms.linux;
  };
})
