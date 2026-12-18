// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.RestAssured;
import io.restassured.specification.RequestSpecification;
class PathParamTemplateUrl {
  void t() throws Exception {
    given().get("{a}{b}", "http:/", "/evil.example/x");
  }
}
