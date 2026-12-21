"""Repo-level contract test runner for packages/avatar."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
AVATAR_TESTS = ROOT / "packages" / "avatar" / "tests"
if str(AVATAR_TESTS) not in sys.path:
    sys.path.insert(0, str(AVATAR_TESTS))

from test_avatar_protocol import (  # noqa: E402,F401
    BundleIntegrityAndSecurityTests,
    ProtocolTargetsAndGuardsTests,
    SchemaFilesTests,
)
from test_embodiment_kernel import (  # noqa: E402,F401
    TestBoundAssetCarrierAndSvgSecurity,
    TestEd25519AndIdentityCertificate,
    TestEmbodimentPurityGuards,
    TestProceduralCarrierAndManifest,
    TestReversibleAttachmentAlgebraAndOpenObjects,
)
from test_embodiment_projection import (  # noqa: E402,F401
    ProjectionContractTests,
    PythonNodeParityTests,
)


if __name__ == "__main__":
    unittest.main()
