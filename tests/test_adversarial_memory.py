import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import time
from core.memory.expiry import MemoryExpiry

class TestAdversarialMemory:
    def setup_method(self):
        self.expiry = MemoryExpiry()
        self.tenant = "course"
        self.user = "student-01"
        self.test_id = f"adv_{int(time.time())}"
    
    def test_duplicate_event(self):
        self.expiry.set_expiry(self.test_id, 60, self.tenant, self.user)
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        
        log = self.expiry.get_audit_log(self.test_id)
        set_actions = [e for e in log if e.get("action") == "set_expiry"]
        assert len(set_actions) >= 2
        
        current = self.expiry.check_expiry(self.test_id)
        assert current["status"] == "active"
        assert current["remaining_seconds"] > 3000
    
    def test_wrong_tenant(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        
        assert self.expiry.check_expiry(self.test_id, "course")["status"] == "active"
        assert self.expiry.check_expiry(self.test_id, "different")["status"] == "denied"
    
    def test_malformed_patch(self):
        with pytest.raises(ValueError):
            self.expiry.set_expiry(self.test_id, -1, self.tenant, self.user)
    
    def test_replayed_webhook(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        
        first = self.expiry.forget(self.test_id, self.tenant, self.user)
        second = self.expiry.forget(self.test_id, self.tenant, self.user)
        
        assert first["status"] == "forgotten"
        assert second["status"] == "forgotten"
    
    def test_manual_forget(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        result = self.expiry.forget(self.test_id, self.tenant, self.user)
        assert result["status"] == "forgotten"
    
    def test_audit_log(self):
        self.expiry.set_expiry(self.test_id, 60, self.tenant, self.user)
        self.expiry.forget(self.test_id, self.tenant, self.user)
        log = self.expiry.get_audit_log(self.test_id)
        assert len(log) >= 2
