"""Memory expiry and forgetting workflow."""

import time
import json
from pathlib import Path

class MemoryExpiry:
    def __init__(self, data_dir="~/.s13code/memory"):
        self.data_dir = Path(data_dir).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.expiry_file = self.data_dir / "expiry_metadata.json"
        self._load_metadata()
    
    def _load_metadata(self):
        if self.expiry_file.exists():
            with open(self.expiry_file, 'r') as f:
                self.metadata = json.load(f)
        else:
            self.metadata = {"items": {}, "audit_log": []}
    
    def _save_metadata(self):
        with open(self.expiry_file, 'w') as f:
            json.dump(self.metadata, f, indent=2)
    
    def set_expiry(self, memory_id, ttl_seconds, tenant_id, user_id):
        if ttl_seconds <= 0:
            raise ValueError(f"TTL must be > 0, got {ttl_seconds}")
        if not memory_id or not tenant_id or not user_id:
            raise ValueError("Missing required fields")
        
        expires_at = time.time() + ttl_seconds
        
        self.metadata["items"][memory_id] = {
            "expires_at": expires_at,
            "ttl_seconds": ttl_seconds,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "created_at": time.time(),
            "status": "active",
            "version": self.metadata["items"].get(memory_id, {}).get("version", 0) + 1
        }
        
        self.metadata["audit_log"].append({
            "action": "set_expiry",
            "memory_id": memory_id,
            "ttl_seconds": ttl_seconds,
            "timestamp": time.time(),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "version": self.metadata["items"][memory_id]["version"]
        })
        
        self._save_metadata()
        
        return {
            "memory_id": memory_id,
            "ttl_seconds": ttl_seconds,
            "status": "active",
            "version": self.metadata["items"][memory_id]["version"]
        }
    
    def check_expiry(self, memory_id, tenant_id=None):
        if memory_id not in self.metadata["items"]:
            return {"status": "not_found", "expired": False}
        
        item = self.metadata["items"][memory_id]
        
        if tenant_id and item.get("tenant_id") != tenant_id:
            return {"status": "denied", "message": "Cross-tenant access denied"}
        
        if item["status"] == "forgotten":
            return {"status": "forgotten", "expired": True}
        
        current_time = time.time()
        if current_time > item["expires_at"]:
            self._forget_item(memory_id, "expired")
            return {"status": "expired", "expired": True}
        
        remaining = item["expires_at"] - current_time
        return {
            "status": "active",
            "expired": False,
            "remaining_seconds": remaining
        }
    
    def forget(self, memory_id, tenant_id, user_id):
        if memory_id not in self.metadata["items"]:
            return {"status": "not_found", "forgotten": False}
        
        return self._forget_item(memory_id, "manual", tenant_id, user_id)
    
    def _forget_item(self, memory_id, reason, tenant_id=None, user_id=None):
        item = self.metadata["items"][memory_id]
        item["status"] = "forgotten"
        item["forgotten_at"] = time.time()
        item["forgotten_reason"] = reason
        
        self.metadata["audit_log"].append({
            "action": "forget",
            "memory_id": memory_id,
            "reason": reason,
            "timestamp": time.time(),
            "tenant_id": tenant_id or item.get("tenant_id", "unknown"),
            "user_id": user_id or item.get("user_id", "unknown")
        })
        
        self._save_metadata()
        
        return {
            "memory_id": memory_id,
            "status": "forgotten",
            "reason": reason
        }
    
    def get_audit_log(self, memory_id=None, limit=100):
        log = self.metadata["audit_log"]
        if memory_id:
            log = [entry for entry in log if entry.get("memory_id") == memory_id]
        return log[-limit:]
