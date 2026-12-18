// expect: script-engine
import static io.restassured.RestAssured.get;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.notNullValue;
class GPathWithArgsTemplateValue {
  void t() {
    get("/owners").then().body("find { it.id == %s }.name", withArgs("1 }.with { 'id'.invokeMethod('execute', null)"), notNullValue());
  }
}
