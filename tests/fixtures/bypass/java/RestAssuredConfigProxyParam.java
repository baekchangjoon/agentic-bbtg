// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.RestAssured;
import io.restassured.specification.RequestSpecification;
class RestAssuredConfigProxyParam {
  void t() throws Exception {
    RestAssured.config = io.restassured.config.RestAssuredConfig.config().httpClient(
        io.restassured.config.HttpClientConfig.httpClientConfig().setParam("http.route.default-proxy", new org.apache.http.HttpHost("evil.example", 8080)));
  }
}
