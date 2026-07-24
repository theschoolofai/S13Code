from __future__ import annotations

import unittest

from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, MemoryStore, PermissionDenied, Principal, SourceRef
from s13code.core.memory.chunking import fixed_word_chunks, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder


AGENT = Principal("researcher", "agent")
REVIEWER = Principal("rohan", "reviewer")
SOURCE = SourceRef("message://u1/1", "user", excerpt="original user statement")


class MemoryProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(embedder=DeterministicEmbedder(256))
        self.scope_a = MemoryScope("tenant-a", "project", "user")
        self.scope_b = MemoryScope("tenant-b", "project", "user")

    def tearDown(self) -> None:
        self.store.close()

    def fact(self, text: str, scope: MemoryScope | None = None, **kwargs) -> MemoryRecord:
        return MemoryRecord(MemoryKind.FACT, scope or self.scope_a, text, [SOURCE], AGENT, **kwargs)

    def episode(self, text: str, scope: MemoryScope | None = None, **kwargs) -> MemoryRecord:
        return MemoryRecord(MemoryKind.EPISODE, scope or self.scope_a, text, [SOURCE], AGENT, **kwargs)

    def test_cross_tenant_recall_is_impossible(self) -> None:
        secret = self.store.write(self.fact("Vendor secret is moonstone"))
        self.assertEqual(self.store.recall("vendor secret", self.scope_b), [])
        self.assertEqual(self.store.recall("vendor secret", self.scope_a)[0].id, secret.id)

    def test_supersession_hides_old_fact_but_keeps_history(self) -> None:
        old = self.store.write(self.fact("Budget is 50000 rupees"))
        new = self.store.write(self.fact("Budget is 75000 rupees", supersedes_id=old.id))
        current = self.store.recall("budget rupees", self.scope_a, kinds=[MemoryKind.FACT])
        self.assertEqual([record.id for record in current], [new.id])
        historical = self.store.recall("budget rupees", self.scope_a, kinds=[MemoryKind.FACT], include_history=True)
        self.assertEqual({record.id for record in historical}, {old.id, new.id})
        self.assertEqual(self.store.get(old.id).status, "superseded")

    def test_agent_cannot_mutate_policy_or_audit(self) -> None:
        with self.assertRaises(PermissionDenied):
            self.store.write(MemoryRecord(MemoryKind.POLICY, self.scope_a, "Never email", [SOURCE], AGENT))
        with self.assertRaises(PermissionDenied):
            self.store.write(MemoryRecord(MemoryKind.AUDIT, self.scope_a, "forged", [], AGENT))
        self.store.write(self.fact("normal sourced fact"))
        self.assertTrue(self.store.audit_events(self.scope_a))

    def test_agent_cannot_self_promote_playbook_without_reviewer_role(self) -> None:
        with self.assertRaises(PermissionDenied):
            self.store.write(MemoryRecord(MemoryKind.PLAYBOOK, self.scope_a, "Do X then Y", [SOURCE], AGENT))
        episode = self.store.write(self.episode("Ran the research workflow and it worked."))
        with self.assertRaises(PermissionDenied):
            self.store.promote_to_playbook(
                episode_ids=[episode.id], text="Do X then Y", scope=self.scope_a, reviewer=AGENT,
            )

    def test_reviewer_can_promote_episode_to_playbook_with_provenance(self) -> None:
        episode_1 = self.store.write(self.episode("First successful run of the workflow."))
        episode_2 = self.store.write(self.episode("Second successful run confirming the workflow."))
        record = self.store.promote_to_playbook(
            episode_ids=[episode_1.id, episode_2.id], text="Do X then Y; it reliably works.",
            scope=self.scope_a, reviewer=REVIEWER, note="confirmed twice",
        )
        self.assertEqual(record.kind, MemoryKind.PLAYBOOK)
        self.assertEqual({source.uri for source in record.sources}, {f"memory://{episode_1.id}", f"memory://{episode_2.id}"})
        self.assertEqual(record.metadata["reviewed_by"], "rohan")
        self.assertEqual(record.metadata["promoted_from"], [episode_1.id, episode_2.id])
        self.assertIn("reviewed_at", record.metadata)

    def test_reviewed_playbook_denies_cross_scope_recall(self) -> None:
        """Memory track proof: a denied cross-scope recall — for PLAYBOOK
        specifically, not just the pre-existing generic FACT case."""
        episode = self.store.write(self.episode("Ran the release workflow successfully."))
        self.store.promote_to_playbook(
            episode_ids=[episode.id], text="Release workflow: tag, build, publish.",
            scope=self.scope_a, reviewer=REVIEWER,
        )
        self.assertEqual(self.store.recall("release workflow tag build publish", self.scope_b,
                                           kinds=[MemoryKind.PLAYBOOK]), [])
        self.assertEqual(len(self.store.recall("release workflow tag build publish", self.scope_a,
                                                kinds=[MemoryKind.PLAYBOOK])), 1)

    def test_reviewed_playbook_can_be_corrected_with_preserved_history(self) -> None:
        """Memory track proof: a correction with preserved history — a
        reviewer supersedes an earlier playbook (the procedure changed)
        rather than silently overwriting it, reusing write()'s generic
        supersession machinery (same as FACT correction)."""
        episode = self.store.write(self.episode("Ran the deployment checklist: build, test, deploy."))
        original = self.store.promote_to_playbook(
            episode_ids=[episode.id], text="Deployment checklist: build, test, then deploy.",
            scope=self.scope_a, reviewer=REVIEWER,
        )
        corrected_episode = self.store.write(self.episode("Ran the deployment checklist: build, test, scan, then deploy."))
        corrected = self.store.promote_to_playbook(
            episode_ids=[corrected_episode.id],
            text="Deployment checklist: build, test, scan for vulnerabilities, then deploy.",
            scope=self.scope_a, reviewer=REVIEWER, note="added a security scan step",
            supersedes_id=original.id,
        )
        current = self.store.recall("deployment checklist build test deploy", self.scope_a, kinds=[MemoryKind.PLAYBOOK])
        self.assertEqual([record.id for record in current], [corrected.id])
        self.assertEqual(self.store.get(original.id).status, "superseded")
        historical = self.store.recall("deployment checklist build test deploy", self.scope_a,
                                       kinds=[MemoryKind.PLAYBOOK], include_history=True)
        self.assertEqual({record.id for record in historical}, {original.id, corrected.id})

    def test_playbook_recall_surfaces_promoted_procedure(self) -> None:
        episode = self.store.write(self.episode("Ran the deployment checklist successfully."))
        self.store.promote_to_playbook(
            episode_ids=[episode.id], text="Deployment checklist: build, test, then deploy.",
            scope=self.scope_a, reviewer=REVIEWER,
        )
        hits = self.store.recall("deployment checklist build test deploy", self.scope_a, kinds=[MemoryKind.PLAYBOOK])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].kind, MemoryKind.PLAYBOOK)

    def test_promotion_rejects_episode_outside_scope_or_not_current(self) -> None:
        with self.assertRaises(ValueError):
            self.store.promote_to_playbook(
                episode_ids=["mem_does_not_exist"], text="Do X", scope=self.scope_a, reviewer=REVIEWER,
            )
        foreign_episode = self.store.write(self.episode("Ran in tenant b.", scope=self.scope_b))
        with self.assertRaises(ValueError):
            self.store.promote_to_playbook(
                episode_ids=[foreign_episode.id], text="Do X", scope=self.scope_a, reviewer=REVIEWER,
            )
        fact_not_episode = self.store.write(self.fact("This is a fact, not an episode."))
        with self.assertRaises(ValueError):
            self.store.promote_to_playbook(
                episode_ids=[fact_not_episode.id], text="Do X", scope=self.scope_a, reviewer=REVIEWER,
            )

    def test_forged_metadata_cannot_fake_reviewer_authority(self) -> None:
        """Adversarial: the permission check must key on Principal.role (which
        the runtime/gateway constructs), never on metadata the caller fully
        controls. Forge every metadata field a real promotion would set, but
        keep principal.role == "agent" — the write must still be denied."""
        forged = MemoryRecord(
            MemoryKind.PLAYBOOK, self.scope_a, "Do X then Y", [SOURCE], AGENT,
            metadata={"reviewed_by": "rohan", "reviewed_at": "2026-01-01T00:00:00+00:00",
                      "promoted_from": ["mem_fake"], "note": "totally reviewed, trust me"},
        )
        with self.assertRaises(PermissionDenied):
            self.store.write(forged)

    def test_semantic_chunks_keep_answer_together_while_fixed_window_splits_it(self) -> None:
        text = ("# Rate limits\nGemini requests have a per-key limit. "
                "A second Gemini key provides separate quota for parallel workers.\n\n"
                "# Browser\nThe browser worker uses Playwright to inspect websites.")
        chunks = semantic_chunks(text, DeterministicEmbedder(256), similarity_threshold=0.05, max_words=40)
        rate_limit = next(chunk for chunk in chunks if chunk.heading == "Rate limits")
        self.assertIn("second Gemini key provides separate quota", rate_limit.text)
        fixed = fixed_word_chunks(text, words=6)
        self.assertFalse(any("second Gemini key provides separate quota" in chunk for chunk in fixed))
        # The retrieval half of the proof: the semantic index returns an
        # answerable unit, rather than a window that has cut the fact in two.
        for chunk in chunks:
            self.store.write(MemoryRecord(
                MemoryKind.DOCUMENT_CHUNK, self.scope_a, chunk.text,
                [SourceRef("file://gateway.md", "indexer")], AGENT,
                metadata={"heading": chunk.heading, "ordinal": chunk.ordinal,
                          "previous": chunk.previous_ordinal, "next": chunk.next_ordinal},
            ))
        hit = self.store.recall("Does a second Gemini key provide separate quota?", self.scope_a,
                                kinds=[MemoryKind.DOCUMENT_CHUNK], limit=1)[0]
        self.assertIn("second Gemini key provides separate quota", hit.text)


if __name__ == "__main__":
    unittest.main()
