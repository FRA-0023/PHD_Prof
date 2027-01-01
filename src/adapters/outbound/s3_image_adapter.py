import time
from pathlib import Path
from typing import List

import boto3
import requests
from botocore.exceptions import ClientError

from src.ports.outbound.image_host_port import IImageHostClient


class S3ImageAdapter(IImageHostClient):
    """
    Adapter per caricare immagini su Cloudflare R2 o bucket AWS S3-compatibili.
    """
    def __init__(self, endpoint_url: str, access_key: str, secret_key: str, bucket_name: str, public_domain: str):
        self.bucket_name = bucket_name.strip()
        # Assicuriamo che public_domain finisca senza slash
        self.public_domain = public_domain.strip().rstrip('/') if public_domain else ""

        # Pulizia dell'endpoint URL (rimuove slash finali e spazi)
        clean_endpoint = endpoint_url.strip().rstrip('/')

        from botocore.config import Config
        self.s3 = boto3.client(
            's3',
            endpoint_url=clean_endpoint,
            aws_access_key_id=access_key.strip(),
            aws_secret_access_key=secret_key.strip(),
            region_name='auto',
            config=Config(s3={'addressing_style': 'path'})
        )
        self._session = requests.Session()

    def upload_image(self, file_path: Path, object_name: str) -> str:
        """
        Esegue l'upload di un'immagine e restituisce l'URL finale offuscato.
        """
        try:
            mime_type = "image/png"
            if file_path.suffix.lower() in [".jpg", ".jpeg"]:
                mime_type = "image/jpeg"

            self.s3.upload_file(
                str(file_path),
                self.bucket_name,
                object_name,
                ExtraArgs={"ContentType": mime_type}
            )
            return self.get_public_url(object_name)
        except ClientError as e:
            print(f"    [Cloudflare R2] Errore di caricamento per {object_name}: {e}")
            raise RuntimeError(f"Impossibile caricare l'immagine {object_name} su R2.") from e

    def image_exists(self, object_name: str) -> bool:
        """
        # PERFORMANCE: Verifica se l'immagine è già presente sul bucket remoto via HEAD request
        # evitando ri-upload pesanti e duplicazione degli asset su Cloudflare R2.
        """
        try:
            self.s3.head_object(Bucket=self.bucket_name, Key=object_name)
            return True
        except ClientError:
            return False
        except Exception:
            return False

    def get_public_url(self, object_name: str) -> str:
        """
        # ARCHITETTURA: Restituisce l'URL pubblico deterministico CDN/R2 per il blocco Notion.
        """
        return f"{self.public_domain}/{object_name}"

    def verify_url(self, url: str, retries: int = 3, delay: float = 0.5) -> bool:
        """Verifies that an uploaded public R2/CDN image URL is reachable and serves an image."""
        if not url or not url.startswith("http"):
            return False

        for attempt in range(retries):
            try:
                with self._session.head(url, timeout=8, allow_redirects=True) as r:
                    if r.status_code == 405:
                        with self._session.get(url, timeout=8, stream=True, allow_redirects=True) as r_get:
                            content_type = (r_get.headers.get("Content-Type") or "").lower()
                            if r_get.status_code == 200 and content_type.startswith("image/"):
                                return True
                    else:
                        content_type = (r.headers.get("Content-Type") or "").lower()
                        if r.status_code == 200 and content_type.startswith("image/"):
                            return True
            except requests.RequestException:
                pass

            if attempt < retries - 1:
                time.sleep(delay * (2 ** attempt))

        return False

    def delete_image(self, object_name: str) -> bool:
        """
        # ARCHITETTURA: Rimozione atomica di un oggetto dal bucket remoto per pulizia duplicati o rollback.
        """
        try:
            self.s3.delete_object(Bucket=self.bucket_name, Key=object_name)
            return True
        except ClientError as e:
            print(f"    [Cloudflare R2] Errore cancellazione per {object_name}: {e}")
            return False

    def list_images(self, prefix: str = "") -> List[str]:
        """
        # PERFORMANCE: Elenco chiavi oggetti presenti nel bucket remoto con paginazione continua.
        """
        keys: List[str] = []
        paginator = self.s3.get_paginator('list_objects_v2')
        try:
            for page in paginator.paginate(Bucket=self.bucket_name, Prefix=prefix):
                for obj in page.get('Contents', []):
                    keys.append(obj['Key'])
        except ClientError as e:
            print(f"    [Cloudflare R2] Errore listing con prefisso '{prefix}': {e}")
        return keys
