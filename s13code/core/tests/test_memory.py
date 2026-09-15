from __future__ import annotations

import unittest

from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, MemoryStore, PermissionDenied, Principal, SourceRef
from s13code.core.memory.chunking import fixed_word_chunks, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder


AGENT = Principal("researcher", "agent")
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


class MemoryForgettingTests(unittest.TestCase):
    """The right-to-be-forgotten workflow: write, authorized recall, an
    authorized forget, a denied cross-tenant forget, and provenance of the
    forgetting itself in the audit trail."""

    def setUp(self) -> None:
        self.store = MemoryStore(embedder=DeterministicEmbedder(256))
        self.owner_scope = MemoryScope("tenant-a", "project", "user-1")
        self.owner = Principal("user-1", "agent")

    def tearDown(self) -> None:
        self.store.close()

    def write_secret(self) -> MemoryRecord:
        return self.store.write(MemoryRecord(MemoryKind.FACT, self.owner_scope,
            "My home address is 12 Lake View Road", [SOURCE], self.owner))

    def test_write_then_authorized_forget_removes_evidence_but_keeps_provenance(self) -> None:
        record = self.write_secret()
        self.assertEqual(self.store.recall("home address", self.owner_scope)[0].id, record.id)

        forgotten = self.store.forget(record.id, requester_scope=self.owner_scope, principal=self.owner,
                                       reason="user requested erasure under data policy")
        self.assertEqual(forgotten.status, "forgotten")
        self.assertEqual(self.store.recall("home address", self.owner_scope), [])
        self.assertEqual(self.store.recall("home address", self.owner_scope, include_history=True), [])

        audit = self.store.audit_events(self.owner_scope)
        forget_entry = next(entry for entry in audit if entry.metadata.get("record_id") == record.id
                             and "forget" in entry.text)
        self.assertEqual(forget_entry.metadata["actor"], "user-1")
        self.assertEqual(forget_entry.metadata["reason"], "user requested erasure under data policy")

    def test_forget_is_denied_across_tenants_even_for_an_operator(self) -> None:
        record = self.write_secret()
        operator_other_tenant = MemoryScope("tenant-b", "project", "user-1")
        with self.assertRaises(PermissionDenied):
            self.store.forget(record.id, requester_scope=operator_other_tenant,
                               principal=Principal("ops-1", "operator"), reason="cross tenant sweep")
        self.assertEqual(self.store.get(record.id).status, "current")

    def test_forget_cannot_be_used_to_erase_another_users_memory_in_the_same_tenant(self) -> None:
        """Adversarial case: a second user in the SAME tenant must not be able
        to forget user-1's private fact just because tenants match."""
        record = self.write_secret()
        attacker_scope = MemoryScope("tenant-a", "project", "user-2")
        with self.assertRaises(PermissionDenied):
            self.store.forget(record.id, requester_scope=attacker_scope,
                               principal=Principal("user-2", "agent"), reason="pretend cleanup")
        self.assertEqual(self.store.get(record.id).status, "current")
        self.assertEqual(self.store.recall("home address", self.owner_scope)[0].id, record.id)

    def test_duplicate_forget_is_idempotent(self) -> None:
        record = self.write_secret()
        self.store.forget(record.id, requester_scope=self.owner_scope, principal=self.owner, reason="first")
        self.store.forget(record.id, requester_scope=self.owner_scope, principal=self.owner, reason="second")
        audit = self.store.audit_events(self.owner_scope)
        forget_entries = [entry for entry in audit if entry.metadata.get("record_id") == record.id
                          and "forget" in entry.text]
        self.assertEqual(len(forget_entries), 1)


if __name__ == "__main__":
    unittest.main()
