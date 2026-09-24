"""Small case used only by opt-in workflow integration tests."""

from pathlib import Path


def foam_header(name: str, cls: str = "dictionary") -> str:
    return f"FoamFile {{ format ascii; class {cls}; object {name}; }}\n"


def write_case(case: Path) -> None:
    for part in ("0", "constant", "system"):
        (case / part).mkdir(exist_ok=True)
    files = {
        "system/blockMeshDict": """convertToMeters 1;
vertices ((0 0 0) (1 0 0) (1 1 0) (0 1 0) (0 0 1) (1 0 1) (1 1 1) (0 1 1));
blocks (hex (0 1 2 3 4 5 6 7) (10 10 10) simpleGrading (1 1 1));
edges ();
boundary (
 inlet { type patch; faces ((0 4 7 3)); }
 outlet { type patch; faces ((1 2 6 5)); }
 walls { type wall; faces ((0 1 5 4) (3 7 6 2) (0 3 2 1) (4 5 6 7)); }
);
mergePatchPairs ();
""",
        "0/U": """dimensions [0 1 -1 0 0 0 0];
internalField uniform (1 0 0);
boundaryField {
 inlet { type fixedValue; value uniform (1 0 0); }
 outlet { type zeroGradient; }
 walls { type slip; }
}
""",
        "0/p": """dimensions [0 2 -2 0 0 0 0];
internalField uniform 0;
boundaryField {
 inlet { type zeroGradient; }
 outlet { type fixedValue; value uniform 0; }
 walls { type zeroGradient; }
}
""",
        "constant/physicalProperties": "viscosityModel constant;\nnu [0 2 -1 0 0 0 0] 1e-05;\n",
        "constant/transportProperties": "transportModel Newtonian;\nnu [0 2 -1 0 0 0 0] 1e-05;\n",
        "constant/momentumTransport": "simulationType laminar;\n",
        "constant/turbulenceProperties": "simulationType laminar;\n",
        "system/controlDict": """application simpleFoam;
startFrom startTime; startTime 0; stopAt endTime; endTime 10;
deltaT 1; writeControl timeStep; writeInterval 11;
purgeWrite 1; writeFormat binary; runTimeModifiable false;
""",
        "system/fvSchemes": """ddtSchemes { default steadyState; }
gradSchemes { default Gauss linear; }
divSchemes { default none; div(phi,U) bounded Gauss linearUpwind grad(U); div((nuEff*dev2(T(grad(U))))) Gauss linear; }
laplacianSchemes { default Gauss linear corrected; }
interpolationSchemes { default linear; }
snGradSchemes { default corrected; }
wallDist { method meshWave; }
""",
        "system/fvSolution": """solvers {
 p { solver GAMG; tolerance 1e-7; relTol 0.05; smoother GaussSeidel; }
 U { solver smoothSolver; smoother symGaussSeidel; tolerance 1e-8; relTol 0.05; }
}
SIMPLE { nNonOrthogonalCorrectors 0; consistent yes; }
relaxationFactors { fields { p 0.3; } equations { U 0.7; } }
""",
    }
    for relative, body in files.items():
        name = Path(relative).name
        cls = "volVectorField" if relative == "0/U" else "volScalarField" if relative == "0/p" else "dictionary"
        (case / relative).write_text(foam_header(name, cls) + body, encoding="utf-8")
