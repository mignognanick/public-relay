"""Registered development-owner sessions. No service-role keys or RLS bypass."""
import threading
import time

import httpx
from fastapi import HTTPException


class OwnerSession:
    def __init__(self, config, client=None):
        self.config=config
        self.client=client or httpx.Client(timeout=10,follow_redirects=False)
        self.lock=threading.Lock()
        self.cached=None
        self.until=0

    def token(self):
        if not self.config.get('QE_RELAY_OWNER_EMAIL') or not self.config.get('QE_RELAY_OWNER_PASSWORD'):
            return self.config.get('QE_RELAY_STORAGE_TOKEN','')
        with self.lock:
            if self.cached and time.monotonic()<self.until:
                return self.cached
            try:
                response=self.client.post(self.config['QE_SUPABASE_URL'].rstrip('/')+'/auth/v1/token?grant_type=password',
                    headers={'apikey':self.config['QE_SUPABASE_PUBLISHABLE_KEY']},
                    json={'email':self.config['QE_RELAY_OWNER_EMAIL'],'password':self.config['QE_RELAY_OWNER_PASSWORD']})
                response.raise_for_status()
                data=response.json()
                if data['user']['id']!=self.config.get('QE_RELAY_OWNER_ID') or data['user'].get('is_anonymous'):
                    raise ValueError('Owner mismatch')
                self.cached=data['access_token']
                self.until=time.monotonic()+max(0,min(int(data.get('expires_in',300))-60,3000))
                return self.cached
            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                self.cached=None
                raise HTTPException(503,'Registered webhook owner session unavailable') from None
