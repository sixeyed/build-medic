"""Unit tests for the deterministic reconcile-to-intent logic (Mode 2).

These exercise drift detection against fake StatefulSet objects, asserting on
the JSON Patch the agent would apply — no cluster. End-to-end behaviour is
verified separately on k3d.
"""

from types import SimpleNamespace

from build_medic.k8s_ops import ANN_COMMAND, ANN_IMAGE, ANN_REPLICAS, K8sOps


def make_sts(*, image, replicas, command=None, args=None, annotations):
    container = SimpleNamespace(image=image, command=command, args=args)
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="server-sts-2", namespace="ci-run-1", annotations=annotations
        ),
        spec=SimpleNamespace(
            replicas=replicas,
            template=SimpleNamespace(spec=SimpleNamespace(containers=[container])),
        ),
    )


class FakeOps(K8sOps):
    """K8sOps with the apps client stubbed to read a fixed sts and record patches."""

    def __init__(self, sts):
        self._sts = sts
        self.patch_body = None
        self.apps = SimpleNamespace(
            read_namespaced_stateful_set=lambda name, ns: self._sts,
            patch_namespaced_stateful_set=self._patch,
        )

    def _patch(self, name, ns, body):
        self.patch_body = body


GOOD_IMAGE = "build-medic/server:good"
EXPECTED_ANN = {ANN_IMAGE: GOOD_IMAGE, ANN_REPLICAS: "1", ANN_COMMAND: ""}


def _paths(ops):
    return {(o["op"], o["path"]) for o in ops}


def test_no_drift_no_action():
    ops = FakeOps(make_sts(image=GOOD_IMAGE, replicas=1, annotations=EXPECTED_ANN))
    result = ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    assert not result.drift_found
    assert ops.patch_body is None


def test_bad_image_reconciled():
    ops = FakeOps(make_sts(image="build-medic/server:typo", replicas=1, annotations=EXPECTED_ANN))
    result = ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    assert result.reconciled
    assert result.needs_pod_roll  # a template patch won't roll a wedged pod
    assert ("replace", "/spec/template/spec/containers/0/image") in _paths(ops.patch_body)
    assert ops.patch_body[0]["value"] == GOOD_IMAGE


def test_replicas_zero_scaled_back():
    ops = FakeOps(make_sts(image=GOOD_IMAGE, replicas=0, annotations=EXPECTED_ANN))
    result = ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    assert result.reconciled
    assert not result.needs_pod_roll  # scaling up creates a fresh pod
    assert ("replace", "/spec/replicas") in _paths(ops.patch_body)


def test_stray_command_stripped():
    ops = FakeOps(
        make_sts(
            image=GOOD_IMAGE,
            replicas=1,
            command=["sh", "-c", "boom"],
            annotations=EXPECTED_ANN,
        )
    )
    result = ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    assert result.reconciled
    assert result.needs_pod_roll
    # Field removal must be an explicit JSON Patch remove, not a null merge.
    assert ("remove", "/spec/template/spec/containers/0/command") in _paths(ops.patch_body)


def test_command_and_args_both_removed():
    ops = FakeOps(
        make_sts(
            image=GOOD_IMAGE,
            replicas=1,
            command=["sh"],
            args=["-c", "boom"],
            annotations=EXPECTED_ANN,
        )
    )
    ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    paths = _paths(ops.patch_body)
    assert ("remove", "/spec/template/spec/containers/0/command") in paths
    assert ("remove", "/spec/template/spec/containers/0/args") in paths


def test_multiple_drifts_all_patched():
    ops = FakeOps(make_sts(image="build-medic/server:typo", replicas=0, annotations=EXPECTED_ANN))
    result = ops.reconcile_to_intent("ci-run-1", "server-sts-2")
    assert result.reconciled
    paths = _paths(ops.patch_body)
    assert ("replace", "/spec/template/spec/containers/0/image") in paths
    assert ("replace", "/spec/replicas") in paths


# ---- run id derivation from namespace ----------------------------------------


def test_run_id_derived_from_build_namespace():
    from build_medic.config import Config

    cfg = Config()
    assert cfg.run_id_for("ci-run-28423323695") == "28423323695"
    # non-build namespaces fall back to the configured run id
    assert cfg.run_id_for("arc-runners") == cfg.run_id


def test_run_url_built_from_repo_and_namespace():
    from build_medic.config import Config

    cfg = Config()
    assert cfg.run_url_for("ci-run-42") == ""  # no repo configured → no link
    cfg.github_repo = "acme/widgets"
    assert cfg.run_url_for("ci-run-42") == ("https://github.com/acme/widgets/actions/runs/42")
    assert cfg.run_url_for("arc-runners") == ""  # not a build namespace


def test_resolution_message_links_run_and_lists_actions():
    from build_medic.notify import build_resolution

    msg = build_resolution(
        run_id="42",
        run_url="https://github.com/o/r/actions/runs/42",
        namespace="ci-run-42",
        client_index="0",
        statefulset="server-sts-0",
        action_summary="uncordon_node",
        timestamp="2026-07-01T00:00:00+00:00",
    )
    assert "remediated a stack" in msg["text"]
    assert "[run `42`](https://github.com/o/r/actions/runs/42)" in msg["text"]
    assert "uncordon_node" in msg["text"]
