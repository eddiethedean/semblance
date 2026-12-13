"""Obtain a fixture token and call the protected order simulator."""

from httpx2 import Client


def main() -> None:
    with Client(base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            "/oauth/token",
            auth=("orders-client", "local-secret"),
            data={"grant_type": "client_credentials", "scope": "orders:read"},
        )
        response.raise_for_status()
        token = response.json()["access_token"]
        response = client.get(
            "/orders/42/status", headers={"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        print(response.json())


if __name__ == "__main__":
    main()
