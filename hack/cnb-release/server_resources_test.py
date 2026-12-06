import copy
import hashlib
import io
import json
import unittest
from urllib.error import HTTPError

import server_resources as resources
from inventory_test import artifact,manifest


class Response(io.BytesIO):
    status=200
    def __init__(self,body):super().__init__(body);self.headers={'Content-Length':str(len(body))}


class ServerResourceTests(unittest.TestCase):
    def fixture(self):
        body=b'public SDK fixture';value=manifest(artifact('tool/v1.tgz',body));value.update(snapshot='1'*16,release='v0.0.1-release',dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        return body,value,json.dumps(value).encode()
    def test_exact_existing_object_is_whole_verified_without_external_origin_fetch(self):
        body,value,raw=self.fixture();calls=[]
        def opener(request,timeout):calls.append(request.full_url);return Response(body)
        plan=resources.plan(raw,'amd64',opener=opener)
        self.assertEqual(plan['missing_count'],0);self.assertEqual(len(calls),1);self.assertTrue(calls[0].startswith(value['dependency_mirror']))
        self.assertEqual(resources.validate_plan(raw,'amd64',plan),[])
    def test_current404_can_reuse_only_explicit_legacy_mirror_same_full_bytes(self):
        body,value,raw=self.fixture();legacy='https://public.example.com/cnb';calls=[]
        def opener(request,timeout):
            calls.append(request.full_url)
            if '/releases/'in request.full_url:raise HTTPError(request.full_url,404,'missing',{},Response(b''))
            return Response(body)
        plan=resources.plan(raw,'amd64',mirrors=[legacy],opener=opener)
        self.assertEqual(plan['resources'][0]['source_url'],legacy+'/tool/v1.tgz');self.assertNotEqual(plan['resources'][0]['source_url'],plan['resources'][0]['target_url'])
        self.assertEqual(resources.validate_plan(raw,'amd64',plan,mirrors=[legacy]),[]);self.assertEqual(len(calls),2)
    def test_missing_needs_gha_fetch_but_403_or_wrong_bytes_never_count_as_missing(self):
        body,value,raw=self.fixture()
        def absent(request,timeout):raise HTTPError(request.full_url,404,'missing',{},Response(b''))
        plan=resources.plan(raw,'amd64',opener=absent);self.assertEqual(resources.validate_plan(raw,'amd64',plan),value['artifacts'])
        for kind in('permission','checksum'):
            def bad(request,timeout):
                if kind=='permission':raise HTTPError(request.full_url,403,'denied',{},Response(b''))
                return Response(b'wrong')
            with self.subTest(kind=kind),self.assertRaises(ValueError):resources.plan(raw,'amd64',opener=bad)
    def test_pending_sha512_is_resolved_from_real_tos_bytes_but_unchecked_body_is_not_reused(self):
        body,value,raw=self.fixture();value['artifacts'][0]['sha256']='';value['artifacts'][0]['checksum']='sha512:'+hashlib.sha512(body).hexdigest();raw=json.dumps(value).encode()
        plan=resources.plan(raw,'amd64',opener=lambda request,timeout:Response(body));self.assertEqual(plan['resources'][0]['sha256'],hashlib.sha256(body).hexdigest())
        self.assertEqual(resources.validate_plan(raw,'amd64',plan),[])
    def test_altered_plan_or_extra_artifact_is_rejected(self):
        body,value,raw=self.fixture();plan=resources.plan(raw,'amd64',opener=lambda request,timeout:Response(body))
        for field in('source_url','target_url','bytes'):
            changed=copy.deepcopy(plan);changed['resources'][0][field]='https://elsewhere.example.com/wrong'if field!='bytes' else 0
            with self.subTest(field=field),self.assertRaises(ValueError):resources.validate_plan(raw,'amd64',changed)
