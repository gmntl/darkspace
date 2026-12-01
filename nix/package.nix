{
  lib,
  stdenv,
  python313Packages,
  playwright-driver,
}:

let
  pyproject = lib.importTOML ../pyproject.toml;
in
python313Packages.buildPythonApplication {
  pname = "darkspace";
  inherit (pyproject.project) version;
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../README.md
      ../LICENSE
      ../src
    ];
  };

  build-system = [ python313Packages.uv-build ];

  dependencies = with python313Packages; [
    cryptography
    httpx
    mcp
    playwright
    pypdf
    starlette
    uvicorn
  ];

  makeWrapperArgs = lib.optionals stdenv.hostPlatform.isLinux [
    "--set-default"
    "PLAYWRIGHT_BROWSERS_PATH"
    "${playwright-driver.browsers-chromium}"
    "--set-default"
    "PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS"
    "true"
  ];

  pythonImportsCheck = [ "darkspace.cli" ];

  meta = {
    description = pyproject.project.description;
    license = lib.licenses.mit;
    mainProgram = "darkspace";
  };
}
