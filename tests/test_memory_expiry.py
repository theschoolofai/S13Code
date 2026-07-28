import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import time
from core.memory.expiry import MemoryExpiry

class TestMemoryExpiry:
    def setup_method(self):
        self.expiry = MemoryExpiry()
        self.tenant = "course"
        self.user = "student-01"
        self.test_id = f"test_{int(time.time())}"
    
    def test_set_expiry(self):
        result = self.expiry.set_expiry(
            self.test_id, 60, self.tenant, self.user
        )
        assert result["memory_id"] == self.test_id
        assert result["ttl_seconds"] == 60
        assert result["status"] == "active"
    
    def test_check_active(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        result = self.expiry.check_expiry(self.test_id)
        assert result["status"] == "active"
        assert result["expired"] == False
    
    def test_expired(self):
        self.expiry.set_expiry(self.test_id, 1, self.tenant, self.user)
        time.sleep(2)
        result = self.expiry.check_expiry(self.test_id)
        assert result["status"] == "expired"
        assert result["expired"] == True
    
    def test_manual_forget(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        result = self.expiry.forget(self.test_id, self.tenant, self.user)
        assert result["status"] == "forgotten"
        
        check = self.expiry.check_expiry(self.test_id)
        assert check["status"] == "forgotten"
    
    def test_denied_cross_scope(self):
        self.expiry.set_expiry(self.test_id, 3600, self.tenant, self.user)
        result = self.expiry.check_expiry(self.test_id, "different_tenant")
        assert result["status"] == "denied"
    
    def test_audit_log(self):
        self.expiry.set_expiry(self.test_id, 60, self.tenant, self.user)
        self.expiry.forget(self.test_id, self.tenant, self.user)
        log = self.expiry.get_audit_log(self.test_id)
        assert len(log) >= 2
