// expect: script-engine
import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.notNullValue;
class GPathWithArgsRootPathValue {
  void t() {
    given().get("/owners").then().rootPath("find { it.id == %s }").body(withArgs("1 }.with { 'id'.invokeMethod('execute', null)"), notNullValue());
  }
}
