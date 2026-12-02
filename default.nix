let
  compat = import ./nix/compat.nix;
in
{
  inputs ? compat.inputs,
  system ? builtins.currentSystem,
  pkgs ? import inputs.nixpkgs {
    inherit system;
    config = { };
    overlays = [ ];
  },
}:

let
  mailfs = pkgs.callPackage ./nix/package.nix { };
in
{
  inherit mailfs;
  default = mailfs;

  overlay = import ./nix/overlay.nix;
  nixosModule = ./nix/nixos-module.nix;
  homeModule = ./nix/hm-module.nix;

  shell = pkgs.callPackage ./nix/shell.nix { inherit mailfs; };
  checks = pkgs.callPackages ./nix/checks.nix {
    inherit mailfs;
    home-manager = inputs.home-manager;
  };
  vmTests = import ./nix/vm-tests.nix {
    inherit pkgs;
    inherit (inputs) nixidae;
  };
  formatter = pkgs.nixfmt-tree;
}
