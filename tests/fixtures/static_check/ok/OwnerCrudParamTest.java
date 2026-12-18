package org.example.petclinic.api;

import static io.restassured.RestAssured.given;
import static org.assertj.core.api.Assertions.assertThat;
import static org.hamcrest.Matchers.*;

import io.restassured.RestAssured;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import io.restassured.specification.RequestSpecification;
import java.util.List;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;

class OwnerCrudParamTest {

    private RequestSpecification request;

    @BeforeAll
    static void base() {
        RestAssured.baseURI = System.getProperty("sut.url", "http://sut:9966");
        RestAssured.basePath = "/petclinic/api";
    }

    @BeforeEach
    void setUp() {
        request = given().contentType(ContentType.JSON).accept(ContentType.JSON);
    }

    @ParameterizedTest(name = "owner {0} {1}")
    @CsvSource({"George, Franklin, 110 W. Liberty St., Madison, 6085551023", "Betty, Davis, 638 Cardinal Ave., Sun Prairie, 6085551749"})
    @DisplayName("creates owners from CSV rows")
    void createsOwner(String first, String last, String address, String city, String phone) {
        String body = """
            {"firstName": "%s", "lastName": "%s", "address": "%s", "city": "%s", "telephone": "%s"}
            """.formatted(first, last, address, city, phone);
        Response r = request.body(body).post("/owners");
        r.then().statusCode(201).body("firstName", equalTo(first)).body("id", greaterThan(0));
        int id = r.path("id");
        given().pathParam("ownerId", id)
            .when().get("/owners/{ownerId}")
            .then().statusCode(200)
            .body("lastName", equalTo(last))
            .body("pets", empty());
    }

    @ParameterizedTest
    @ValueSource(ints = {-1, 0, 999999})
    void unknownOwnerIs404(int id) {
        given().get("/owners/" + id).then().statusCode(anyOf(is(404), is(400)));
    }

    @Nested
    class Search {
        @Test
        void findsByLastName() {
            List<String> names = given().queryParam("lastName", "Davis")
                .when().get("/owners")
                .then().statusCode(200)
                .extract().jsonPath().getList("findAll { it.city == 'Sun Prairie' }.lastName", String.class);
            assertThat(names).isNotEmpty().allMatch(n -> n.startsWith("D"));
        }
    }
}
