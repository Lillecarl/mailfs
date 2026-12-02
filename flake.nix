{
  description = "mailfs: an IMAP account as a FUSE filesystem, with an SMTP outbox";

  inputs = {
    nixpkgs.url = "https://channels.nixos.org/nixpkgs-unstable/nixexprs.tar.xz";
    # Read by nix/compat.nix, so default.nix uses this same lock.
    flake-compatish.url = "github:lillecarl/flake-compatish";
    # vivarium, the VM test runner, lives in this monorepo.
    nixidae = {
      url = "github:nixidae/nixidae";
      flake = false;
    };
    # Only for the check that evaluates the home-manager module.
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  # A wrapper. Every output is an attribute of default.nix.
  outputs =
    inputs:
    let
      inherit (inputs.nixpkgs) lib;
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      perSystem = lib.genAttrs systems (system: import ./default.nix { inherit inputs system; });
      forAllSystems = f: lib.mapAttrs (_: f) perSystem;
    in
    {
      packages = forAllSystems (p: {
        inherit (p) default mailfs;
      });
      devShells = forAllSystems (p: {
        default = p.shell;
      });
      checks = forAllSystems (p: p.checks);
      formatter = forAllSystems (p: p.formatter);

      overlays.default = import ./nix/overlay.nix;
      nixosModules.default = ./nix/nixos-module.nix;
      homeModules.default = ./nix/hm-module.nix;
    };
}
