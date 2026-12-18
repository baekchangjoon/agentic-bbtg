// expect: network-host
import static io.restassured.RestAssured.*;
class NetworkBaseUriStaticImport {
    void t(String h) { baseURI = "http://" + h; get("/owners"); }
}
