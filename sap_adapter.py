"""Read-only SAP Gateway OData V2 employee adapter.

The service root, entity set and SAP property mapping are deployment-specific.
No SAP write operations are implemented.
"""
import base64
import json
import os
import urllib.parse
import urllib.request

FIELDS = ('id','name','designation','department','project','status','email','manager_name','manager_email')

class SapError(Exception):
    pass

def _config(config):
    root=config.get('SAP_ODATA_SERVICE_ROOT','').rstrip('/')+'/'
    entity=config.get('SAP_ODATA_ENTITY_SET','')
    try: mapping=json.loads(config.get('SAP_ODATA_FIELD_MAP','{}'))
    except ValueError as ex: raise SapError('Invalid SAP field map JSON') from ex
    parsed=urllib.parse.urlparse(root)
    if parsed.scheme!='https' or not parsed.netloc or not entity or any(c in entity for c in '/?&#'):
        raise SapError('Set HTTPS SAP_ODATA_SERVICE_ROOT and SAP_ODATA_ENTITY_SET')
    if set(mapping)!=set(FIELDS) or not all(isinstance(v,str) and v for v in mapping.values()):
        raise SapError('SAP_ODATA_FIELD_MAP must map all nine application fields to SAP properties')
    return root,entity,mapping

def _headers(config):
    mode=config.get('SAP_AUTH_MODE','bearer').lower()
    h={'Accept':'application/json','DataServiceVersion':'2.0'}
    if mode=='bearer':
        token=config.get('SAP_API_TOKEN','')
        if not token: raise SapError('SAP_API_TOKEN is missing')
        h['Authorization']='Bearer '+token
    elif mode=='basic':
        user=config.get('SAP_USER','');password=config.get('SAP_PASSWORD','')
        if not user or not password: raise SapError('SAP_USER or SAP_PASSWORD is missing')
        h['Authorization']='Basic '+base64.b64encode(f'{user}:{password}'.encode()).decode()
    else: raise SapError('Unsupported SAP_AUTH_MODE')
    if config.get('SAP_CLIENT'): h['sap-client']=config['SAP_CLIENT']
    return h

def fetch_employees(opener=urllib.request.urlopen, max_pages=1000, config=None):
    config=config or os.environ
    root,entity,mapping=_config(config)
    headers=_headers(config)
    query=urllib.parse.urlencode({'$format':'json','$top':'200','$select':','.join(dict.fromkeys(mapping.values()))})
    url=urllib.parse.urljoin(root,entity)+'?'+query
    allowed_host=urllib.parse.urlparse(root).netloc
    seen=set()
    output=[]
    for _ in range(max_pages):
        parsed=urllib.parse.urlparse(url)
        if parsed.scheme!='https' or parsed.netloc!=allowed_host or not parsed.path.startswith(urllib.parse.urlparse(root).path):
            raise SapError('SAP pagination URL left the configured service')
        if url in seen: raise SapError('SAP pagination loop detected')
        seen.add(url)
        request=urllib.request.Request(url,headers=headers)
        try:
            with opener(request,timeout=25) as response:
                if int(response.headers.get('Content-Length','0'))>5_000_000: raise SapError('SAP page too large')
                raw=response.read(5_000_001)
                if len(raw)>5_000_000: raise SapError('SAP page too large')
                payload=json.loads(raw)
        except SapError: raise
        except Exception as ex: raise SapError(f'SAP request failed: {type(ex).__name__}') from ex
        data=payload.get('d') if isinstance(payload,dict) else None
        if not isinstance(data,dict) or not isinstance(data.get('results'),list):
            raise SapError('Expected OData V2 d.results array')
        for item in data['results']:
            if not isinstance(item,dict): raise SapError('Invalid SAP employee row')
            row={field:str(item.get(prop) or '').strip() for field,prop in mapping.items()}
            if not row['id'] or not row['name'] or not row['email'] or not row['manager_email']:
                raise SapError('SAP employee row lacks required ID, name or email')
            output.append(row)
        next_url=data.get('__next')
        if not next_url: return output
        url=urllib.parse.urljoin(url,next_url)
    raise SapError('SAP pagination exceeded safety limit')
