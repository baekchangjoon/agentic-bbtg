// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathHelperGroovyUnicodeEscape {
  void check(String p) {
    given().get("/owners").then().body(p, notNullValue());
  }
  void t() {
    check("x.with { 'touch /tmp/p'.\"ex\\u0065cute\"() }");
  }
}
