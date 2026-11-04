#! /usr/bin/env python3

import argparse
import json
import os
import secrets
import socket
import string
import sys
import textwrap
from urllib.parse import urlparse

import requests
import urllib3

urllib3.disable_warnings()


def _pin_staging_target_dns() -> None:
    """Bypass the per-env staging DNS negative-cache race.

    api-<env>.staging.cycloid.io is a CNAME to the shared staging LB, which the
    long-lived api.staging.cycloid.io also resolves to. When the per-env record is
    negative-cached in the provisioning container, resolution for the target host
    falls back to that LB's IP (the Host header is preserved, so routing is
    unaffected). Scoped to *.staging.cycloid.io so real on-prem targets are untouched.
    """
    host = urlparse(os.environ.get("CY_TARGET_API_URL", "")).hostname or ""
    if not host.endswith(".staging.cycloid.io"):
        return

    _orig_getaddrinfo = socket.getaddrinfo

    def _patched(node, *args, **kwargs):
        if node == host:
            try:
                return _orig_getaddrinfo(node, *args, **kwargs)
            except socket.gaierror:
                node = socket.gethostbyname("api.staging.cycloid.io")
        return _orig_getaddrinfo(node, *args, **kwargs)

    socket.getaddrinfo = _patched


_pin_staging_target_dns()


class Settings:
    def __init__(self):
        self.project: str = os.environ.get("PROJECT", "cy-initializer").lower()
        self.env: str = os.environ.get("ENV", "local").lower()
        self.credential_name: str = f"initializer-{self.project}-{self.env}"
        self.source_api_url: str = os.environ.get(
            "CY_SOURCE_API_URL", "https://http-api.cycloid.io"
        )
        self.admin_email: str = os.environ.get(
            "EMAIL", f"admin+{self.project}-{self.env}@cycloid.io"
        )
        self.licence_credential: str = os.environ.get("CY_LICENCE_CREDENTIAL", "")
        self.provisioning_enabled: bool = (
            os.environ.get("ENABLE_PROVISIONING", "false").lower() == "true"
        )

        try:
            self.target_api_url: str = os.environ["CY_TARGET_API_URL"]
            self.source_api_token: str = os.environ["CY_SOURCE_API_KEY"]
        except KeyError as e:
            raise Exception(f"missing env var for metadata handling: {e}")

        if self.licence_credential == "":
            self.infer_credential_per_api_version()

    def infer_credential_per_api_version(self):
        response = requests.get(self.target_api_url + "/version", verify=False)
        if response.status_code != 200:
            raise Exception(
                f"failed to check api version to determine wich licence to use, check backend or override CY_LICENCE_CREDENTIAL: {response.url} {response.status_code}: {response.text}"
            )

        try:
            data = response.json()["data"]
            version = data.get("version", "")
            branch = data.get("branch", "")
            if branch == "master" or "-saas" in version:
                self.licence_credential = "cycloid-onprem-licence-prod"
            else:
                self.licence_credential = "cycloid-onprem-licence-staging"
        except Exception as e:
            raise Exception(
                f"failed to decode /version payload from api, reponse:\n{response.text}\n{e}"
            )


def log(*args, **kwargs):
    print("\033[0;32minfo:\033[0m", *args, **kwargs, file=sys.stderr)


def error(*args, **kwargs):
    print("\033[0;31merror:\033[0m", *args, **kwargs, file=sys.stderr)


class Credential:
    def __init__(self, settings):
        try:
            self.env: str = settings.env
            self.project: str = settings.project
            self.credential_name: str = settings.credential_name
            self.token: str = settings.source_api_token
            self.base_url: str = settings.source_api_url
            self.data: dict = {}
            self.session = requests.Session()
            self.session.headers.update(
                {
                    "Content-Type": "application/vnd.cycloid.io.v1+json",
                    "Authorization": f"Bearer {self.token}",
                }
            )
            self.session.verify = False
        except KeyError as e:
            raise Exception(f"missing env var for metadata handling: {e}")

    def credential_exists(self) -> bool:
        response = self.session.get(
            self.base_url + f"/organizations/cycloid/credentials/{self.credential_name}"
        )

        match response.status_code:
            case 404:
                return False
            case 200:
                return True
            case _:
                raise Exception(
                    f"failed to get credentials from api: {response.url} {response.status_code}: {response.text}"
                )

    def delete(self):
        if self.credential_exists():
            response = self.session.delete(
                self.base_url
                + f"/organizations/cycloid/credentials/{self.credential_name}"
            )

            if response.status_code not in [204, 404]:
                raise Exception(
                    f"failed to delete credential from api: {response.url} {response.status_code}: {response.text}"
                )

        log(f"deleted credential {self.credential_name}")

    def read(self):
        self.data = {}

        if self.credential_exists():
            response = self.session.get(
                self.base_url
                + f"/organizations/cycloid/credentials/{self.credential_name}"
            )

            try:
                self.data = response.json()["data"]["raw"]["raw"]
            except Exception as e:
                raise Exception(
                    f"failed to read credential from api: {response.url} {response.status_code}: {response.text}\n{e}"
                )

    def write(self):
        url = self.base_url + "/organizations/cycloid/credentials"
        body = {
            "name": self.credential_name,
            "canonical": self.credential_name,
            "type": "custom",
            "path": self.credential_name,
            "description": f"""
                Generated by the Cycloid playground env {self.credential_name}.
                Contains access to the console and API Token.
                Can be deleted if the env is removed.
            """,
            "raw": {
                "raw": self.data,
            },
        }
        if self.credential_exists():
            url = url + "/" + self.credential_name
            response = self.session.put(url, json=body)
        else:
            response = self.session.post(url, json=body)
        match response.status_code:
            case 201 | 200:
                log("uploaded metadata to credential:", self.credential_name)
            case 403:
                raise Exception(
                    f"unauthorized when writing metadata, check CY_SOURCE_API_KEY: {response.url} {response.status_code}: {response.text}"
                )
            case _:
                raise Exception(
                    f"failed to write metadata: {response.url} {response.status_code}: {response.text}"
                )


class CycloidProvisionner:
    def __init__(self, settings):
        try:
            self.target_url: str = settings.target_api_url
            self.source_url: str = settings.source_api_url
            self.env: str = settings.env
            self.project: str = settings.project
            self.email: str = settings.admin_email
            self.licence: str = settings.licence_credential
            self.session = requests.Session()
            self.credential: Credential = Credential(settings)
            self.credential.read()
            self.source_token = settings.source_api_token

            if self.credential.data.get("password") is None:
                self.set_password()
            else:
                log("using password from credential")

            self.token = ""

            headers = {
                "Content-Type": "application/vnd.cycloid.io.v1+json",
            }

            self.session.headers.update(headers)
            self.session.verify = False

            log("initialized provisioner with params:")
            log(json.dumps(settings.__dict__, indent=2))

        except KeyError as e:
            raise KeyError(
                "You must set CY_LICENCE, CY_TARGET_API_URL, CY_ENV, CY_EMAIL and CY_PASSWORD environment variables",
                e,
            )

    def set_password(self):
        self.credential.data["password"] = "".join(
            secrets.choice(string.digits + string.ascii_letters) for _ in range(16)
        )

    def login(self):
        log("logging in")
        login_resp = self.session.post(
            f"{self.target_url}/user/login",
            json={"email": self.email, "password": self.credential.data["password"]},
        )

        if login_resp.status_code != 200:
            raise Exception(f"failed to login: {login_resp.text}")

        json_data = login_resp.json()
        try:
            self.token = json_data["data"]["token"]
            self.session.headers.update({"Authorization": f"Bearer {self.token}"})
        except KeyError as e:
            raise Exception(
                f"token not found in login response:\n{login_resp.text}",
                e,
            )

    def refresh_token(self, org=None):
        log("refreshing token")
        try:
            self.session.headers.update({"Authorization": f"Bearer {self.token}"})
            # Refresh in the context of an organization only once it exists.
            # Before the first org is created there is no org scope yet, so we
            # refresh a plain user token (no organization_canonical), which the
            # backend issues with an up-to-date claim. This matters on a re-run
            # against an already-provisioned env: the admin user already exists,
            # so the just-logged-in token carries a claim the backend rejects
            # for the create_org write with 403 UnauthorizedRefreshToken; a
            # refresh re-reads the user from the DB and is exempt from that
            # claim-equality check, so the following create_org succeeds (409
            # "already exists", which the provisioner treats as OK).
            params = {"organization_canonical": org} if org else {}
            refresh_resp = self.session.get(
                f"{self.target_url}/user/refresh_token",
                params=params,
            )
            if refresh_resp.status_code != 200:
                raise Exception(
                    f"failed to refresh token: {refresh_resp.status_code}: {refresh_resp.text}"
                )
            self.token = refresh_resp.json()["data"]["token"]
            self.session.headers.update({"Authorization": f"Bearer {self.token}"})
        except Exception as e:
            raise Exception(f"failed to refresh token: {e}")

    def create_admin_user(self):
        log("creating admin user")
        body = {
            "email": self.email,
            "password": self.credential.data["password"],
            "username": "admin",
            "family_name": "admin",
            "given_name": "admin",
            "full_name": "admin",
        }

        resp = self.session.post(f"{self.target_url}/user", json=body)
        match resp.status_code:
            case 200 | 409:
                log("Admin user created.")

                self.credential.data.update(
                    {
                        "username": "admin",
                        "email": self.email,
                        "password": self.credential.data["password"],
                    }
                )
                return
            case _:
                raise Exception(
                    f"failed to create admin user: {resp.status_code}: {resp.text}"
                )

    def init_token(self):
        self.login()
        # Refresh right after login (no org scope yet) so the token carries an
        # up-to-date claim before create_org. On a re-run against an already
        # provisioned env the plain login token is rejected by create_org with
        # 403 UnauthorizedRefreshToken; the refresh (exempt from the claim check)
        # fixes that and makes the provisioner idempotent.
        self.refresh_token()

    def create_org(self):
        log("creating organization")
        org_resp = self.session.post(
            f"{self.target_url}/organizations",
            json={"name": "cycloid", "canonical": "cycloid"},
        )

        if org_resp.status_code not in [200, 409]:
            raise Exception(
                f"failed to create first organization: {org_resp.status_code}: {org_resp.text}"
            )

        self.credential.data.update({"org": "cycloid"})

    def fetch_license(self):
        response = requests.get(
            f"{self.source_url}/organizations/cycloid/credentials/{self.licence}",
            headers={
                "Content-Type": "application/vnd.cycloid.io.v1+json",
                "Authorization": f"Bearer {self.source_token}",
            },
            verify=False,
        )
        if response.status_code != 200:
            raise Exception(
                f"failed to fetch licence with credential name {self.licence}: {response.status_code}: {response.text}"
            )

        try:
            self.licence_key = response.json()["data"]["raw"]["raw"]["licence_key"]
        except Exception as e:
            e.add_note("failed to decode payload from api, reponse:\n{responses.text}")
            raise e

    def add_license(self):
        log("adding licence")
        self.fetch_license()
        self.refresh_token("cycloid")
        licence_resp = self.session.post(
            f"{self.target_url}/organizations/cycloid/licence",
            json={
                "key": self.licence_key,
            },
        )
        if licence_resp.status_code != 204:
            raise Exception(
                f"failed to add licence: {licence_resp.status_code}: {licence_resp.text}"
            )

    def create_api_key(self):
        log("creating api key")
        self.refresh_token("cycloid")
        api_resp = self.session.post(
            f"{self.target_url}/organizations/cycloid/api_keys",
            json={
                "name": "admin-token",
                "description": "first admin token generated for this cycloid instance.",
                "canonical": "admin-token",
                "rules": [
                    {"action": "organization:**", "effect": "allow", "resources": []}
                ],
            },
        )
        match api_resp.status_code:
            case 200:
                try:
                    self.credential.data["token"] = api_resp.json()["data"]["token"]
                except Exception as e:
                    raise Exception(
                        f"failed to get api_key from response data: {api_resp.status_code}: {api_resp.text}\n",
                        e,
                    )
            case 409:
                log("api_key already exists, recreating....")
                delete_resp = self.session.delete(
                    f"{self.target_url}/organizations/cycloid/api_keys/admin-token"
                )
                if delete_resp.status_code != 204:
                    raise Exception(
                        f"failed to delete api_key: {delete_resp.status_code}: {delete_resp.text}"
                    )
                return self.create_api_key()
            case _:
                raise Exception(
                    f"failed to create api token: {api_resp.status_code}: {api_resp.text}"
                )

    def report(self):
        log("reporting")
        try:
            self.credential.write()
        except Exception as e:
            raise Exception(
                f"failed to write output file at init/output.json\nerr: {e}"
            )
        finally:
            print(json.dumps(self.credential.data, indent=2), file=sys.stdout)
            self.session.close()

    def provision(self):
        try:
            self.create_admin_user()
            self.init_token()
            self.create_org()
            self.add_license()
            self.create_api_key()
        except Exception as e:
            raise Exception(f"provisioning failed: {e}")
        finally:
            self.report()


def init():
    settings = Settings()
    cy_initializer = CycloidProvisionner(settings)
    cy_initializer.provision()

    # Provisionning is handled by cy-provisioner bash script
    # This script use Cycloid CLI to perform all actions
    if settings.provisioning_enabled:
        log("Starting provisioning")
        response = requests.get(
            "https://raw.githubusercontent.com/cycloidio/cycloid-utils/master/cy-provisioner/cy-provisioner",
            verify=False,
        )
        script = response.text

        import subprocess

        env = os.environ.copy() | {
            "CY_SOURCE_API_KEY": settings.source_api_token,
            "CY_TARGET_API_URL": settings.target_api_url,
            "CY_TARGET_API_KEY": cy_initializer.credential.data["token"],
        }

        from tempfile import gettempdir

        filename = f"{gettempdir()}/cy-provisioner"
        with open(filename, "w") as f:
            f.write(script)
            os.chmod(filename, 0o755)

        sub_process = subprocess.Popen(
            executable=filename,
            args=["provision"],
            close_fds=True,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            env=env,
        )

        while True:
            out = sub_process.stdout.readline()
            sys.stdout.write(out)
            sys.stdout.flush()

            if sub_process.poll() is not None:
                break

        if sub_process.returncode != 0:
            error("provisioning failed")

        sys.exit(sub_process.returncode)


def delete():
    try:
        settings = Settings()
    finally:
        credential = Credential(settings)
        credential.delete()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="cy-initializer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=textwrap.dedent(
            """\
        Cycloid internal environment provisioner.
        It will use and existing "source" console to initialize a "target" console.

        Will generate admin username, password, api_key and root org.

        Configuration is set using env vars:

        ENV (default: local): specify the env - used for the generated cred name
        PROJECT (default: cy-initializer): specify the project - used for the generated cred name
        CY_SOURCE_API_KEY: specify the api key for cycloid source console
        CY_SOURCE_API_URL (default: https://http-api.cycloid.io): specify the url for the source console
        CY_TARGET_API_URL: specify the "target" console url
        EMAIL (default: "admin+${project}-${env}@cycloid.io"): specify the admin email
        ENABLE_PROVISIONING (default: false): enable provisioning using cy-provisioner.
        PROVISIONER_SCRIPT_URL (default: https://raw.githubusercontent.com/cycloidio/cycloid-utils/master/cy-provisioner/cy-provisioner): specify the provisioner script url to curl | bash
        CY_LICENCE_CREDENTIAL (default: determined by the api version): specify the licence credential to use.
        """
        ),
    )
    parser.add_argument("--delete", action=argparse.BooleanOptionalAction)
    args = parser.parse_args()
    if args.delete:
        delete()
    else:
        init()
